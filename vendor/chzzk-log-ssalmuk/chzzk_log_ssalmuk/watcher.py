"""상시 시청: 스케줄러 + player + claimer + 세션 관리 + 알림·요약.

상태: STARTING → WATCHING ↔ RECOVERING, 볼 방송이 없거나 활성 시간대 밖이면 IDLE, 로그인이 안 되면
LOGIN_REQUIRED, 사용자가 멈추면 PAUSED(PoC가 도는 동안에도 PAUSED). 예외가 이어지면 ERROR에서 쉬었다가 다시 시작한다.

- Chrome은 앱이 직접 띄우고 CDP로 조작한다(app/tab.py). 30초 조회는 Network 도메인을 켜지 않은 연결로 한다
  (Playwright가 켜는 응답 본문 버퍼가 렌더러 메모리를 키웠다, 시험으로 확인). 화질 메뉴만 Playwright를 잠깐 붙인다.
- 광고는 끝날 때까지 기다린다. SKIP은 누르지 않는다.
- 화질 기본은 플레이어 메뉴의 최저 항목(360p). 144p(재생 목록 주소 바꿈)는 시험용 설정이다.
- 1시간 보상(WATCH_1_HOUR)은 화면 버튼으로, 다른 대기 보상은 설정에 따라 API(PUT)로 받는다.
- 재생 감시: 멈추면 play() → 새로고침 → Chrome 재시작 순으로 복구한다. 복구 중에는 10초마다 본다.
- 스케줄러: 60초마다 후보 채널의 공개 방송 상태를 보고 순위가 가장 높은 방송을 본다(app/scheduler.py).
  우선순위는 고정 채널(pin, 방송 중일 때) → 수집 그룹(설정 channels) → 그 밖의 팔로우 채널(include_followings).
  고정 채널은 수집 그룹·팔로우 목록 밖이어도 공개 API로 방송 상태를 본다. 채널을 바꿀 때는 같은 Chrome에서 주소만 옮긴다.
- 로그인: 쿠키 방식. 로그인이 안 되는 쿠키는 표시해 두고 새 쿠키가 올라올 때까지 다시 쓰지 않는다.
  쿠키는 관리 화면에서 올린 저장 파일만 쓴다(환경 변수 NID_AUT/NID_SES는 읽지 않는다).
- Chrome 샌드박스: CHROME_SANDBOX(기본 켬). 띄울 때마다 renderer 네임스페이스로 걸렸는지 보고 상태(sandbox)에 낸다.
  켜고 띄웠는데 샌드박스를 만들지 못하면 조용히 끄지 않고 ERROR 상태에 안내를 내며 기존 간격으로 다시 시도한다.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import random
import re
import signal
import time
import urllib.parse
import urllib.request
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import browser, chzzk, cookies, scheduler
from .accrual import Accrual
from .cdp import Conn
from .config import CHANNEL_ID as _CHANNEL_ID
from .config import MAX_CHANNELS, Config, ConfigReadOnly, ConfigUnreadable
from .notifier import Notifier
from .store import KST, Store, now_iso
from .tab import Tab, cookie_list, launch_args

log = logging.getLogger("watcher")

HOLD_REASON_MAX = 80       # 바깥 멈춤 사유 길이 상한(상태·로그에 그대로 나간다)
STATES = ("STARTING", "WATCHING", "RECOVERING", "IDLE", "LOGIN_REQUIRED", "PAUSED", "ERROR")
SCHED_SEC = 60             # 시청 중 방송 상태 확인
LOGIN_CHECK_SEC = 600      # 로그인 확인
SHOT_SEC = 300             # 화면(관리 화면 카드용)
TIER_CHECK_SEC = 3600
RECOVER_POLL = 10          # 복구 중 확인 간격
HOUR_PENDING_POLLS = 4      # 목록에서 빠진 1시간 보상의 금액을 이만큼 조회하며 기다린다
HOUR_FAIL_LIMIT = 3        # 1시간 보상이 있는데 버튼을 이 횟수만큼 못 누르면 selector_broken
CLAIM_TRY_LIMIT = 3        # 다른 대기 보상 PUT은 보상마다 이 횟수까지만
SANDBOX_BLANK_TRIES = 10   # 띄운 직후 판정이 없으면 빈 페이지에서 1초 간격으로 이만큼 더 본다(원격 페이지를 열기 전)
PUBLIC_MAX_BYTES = 1 << 20  # 공개 API 응답 크기 상한(방송 상태 응답은 수 KB)
QUALITY_TRIES = 6          # 페이지 하나에서 화질 메뉴를 고르는 최대 횟수(고를 때마다 Playwright를 붙인다)
# 메모리 지킴. 조회를 CDP로 옮긴 뒤로는 거의 쓰이지 않아야 한다(원인 확인함). 안전망으로 남긴다.
MEM_SOFT_MB = 900          # 넘으면 1시간 보상을 받은 직후 Chrome을 다시 띄운다
MEM_HARD_MB = 1250         # 넘으면 바로 다시 띄운다(컨테이너 상한 1536 MB)
METRICS_SEC = 300
LOGIN_RETRY_SEC = 600
STALE_CHROME_WAIT = 2      # 쿠키를 지운 뒤 남은 Chrome을 끄고 프로필이 풀리기를 기다리는 시간
INACTIVE_TTL = 6 * 3600    # 통나무가 꺼진 채널을 건너뛰는 시간
FOLLOW_REFRESH_SEC = 3600  # 팔로잉 목록(탭 안 API)
FOLLOW_LIVE_SEC = 300      # 방송 중인 팔로잉(탭 안 API, 시청 중일 때)
FOLLOW_PUBLIC_SEC = 300    # Chrome이 꺼진 동안 팔로잉 방송 확인(공개 API) 간격. 3순위 판단과 설정 탭 표시용 확인이 따로 쓴다
FOLLOW_SHOW_TICK = 60      # 표시용 팔로우 방송 확인 루프가 깨는 간격
FOLLOW_SHOW_FAILS = 3      # 표시용 확인이 연달아 이만큼 전송 실패(연결 오류·5xx·429)면 이번 회차를 그만둔다(네트워크가 죽었을 때 붙잡지 않게)
FOLLOW_VIEW_SEC = 120      # 설정 탭이 팔로우 목록(/api/channels)을 읽은 지 이만큼 안일 때만 표시용 확인을 돈다(화면은 15초마다 다시 읽음)
FOLLOW_MAX = 50
LIVE_CHECK_BUDGET = 45     # 판단용 방송 확인 한 번의 시간 상한(초). 넘으면 남은 채널은 모름으로 두고 다음 확인에서 본다
LIVE_STALE_SEC = 900       # 관리 화면 팔로우 목록: 이보다 오래된 방송 상태는 "확인 못 함"으로 낸다
HOUR_EXPIRE_MIN = 55       # 처음 본 지 이만큼 지나 받지 못한 채 사라진 1시간 보상은 만료로 본다(1시간 안에 받지 못함)
ELSEWHERE_KEEP = 200       # "다른 기기에서 받으세요"를 보낸 claimId를 이만큼 기억한다(보상마다 한 번)
ELSEWHERE_RETRY_SEC = 300  # 그 알림 보내기가 실패하면 이만큼 뒤에 다시 보낸다
ELSEWHERE_TRIES = 3        # 보상마다 보내기 시도 상한
BALANCES_SEC = 3600
SIM_OFFLINE_SEC = 600      # "방송 종료 흉내" 시험의 길이
CAPTURE_MAX_MIN = 15
LIVE_HINT_MAX_AGE = 150    # 외부 방송 상태 힌트를 신선하다고 보는 최대 나이(초)
PUBLIC_UA = browser.UA_TEMPLATE.format(major="158")
_QUERY_VALUE = re.compile(r"=[^&]*")
_HEX = re.compile(r"[0-9a-f]{32}")
_NUM = re.compile(r"/\d{3,}(?=/|$)")


def public_get(url: str, timeout: float = 15) -> dict:
    """쿠키 없이 공개 API를 부른다(방송 확인)."""
    req = urllib.request.Request(url, headers={"User-Agent": PUBLIC_UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(PUBLIC_MAX_BYTES + 1)
            if len(body) > PUBLIC_MAX_BYTES:
                return {"error": "TooLarge"}
            return {"status": r.status, "json": json.loads(body or b"null")}
    except urllib.error.HTTPError as e:
        return {"status": e.code}
    except Exception as e:
        return {"error": type(e).__name__}


def as_int(v: Any, default: int = 0) -> int:
    """치지직 응답의 숫자 필드. 정수·유한 실수만 받고 나머지(글자, bool, None)는 default."""
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return v
    if isinstance(v, float) and math.isfinite(v):
        return int(v)
    return default


_KEEP_SEGMENT = re.compile(r"[0-9a-f]{32}")  # 채널 ID는 묶음 키({ch})에 쓰므로 남긴다
_SEGMENT_EXT = re.compile(r"\.(m4s|m4v|m4a|ts|mp4|aac|m3u8|vtt|json|js|css|html?|png|jpe?g|webp|gif|svg|ico|woff2?)$", re.I)
TOKEN_SEGMENT_LEN = 24  # 이 길이 이상인 경로 조각은 토큰일 수 있어 지운다(40자리 16진수, 짧은 JWT)


def _redact_segment(seg: str) -> str:
    if not seg:
        return seg
    dec = urllib.parse.unquote(seg)
    if _KEEP_SEGMENT.fullmatch(dec):
        return seg
    if any(c in dec for c in "=~,;@") or len(dec) >= TOKEN_SEGMENT_LEN or len(seg) >= 65:
        ext = _SEGMENT_EXT.search(dec)
        return "…" + (ext.group(0) if ext else "")  # 확장자는 남겨 영상 요청 묶음 판정이 되게 한다
    return seg


def redact_path(host_path: str) -> str:
    """요청 기록용: 호스트 앞 user:pw@를 떼고, 경로 조각을 퍼센트 디코딩해 토큰처럼 보이는 것(=·~·,·;·@ 포함,
    24자 이상)을 …로 바꾼다. 정확히 32자리 16진수인 조각(채널 ID)과 파일 확장자는 남긴다. 짧은 토큰은 끝까지
    구분할 수 없다(README: 붙이기 전에 가린다)."""
    scheme, sep, rest = host_path.partition("://")
    host, slash, path = rest.partition("/")
    host = host.rpartition("@")[2]
    if not slash:
        return f"{scheme}{sep}{host}"
    return f"{scheme}{sep}{host}/" + "/".join(_redact_segment(x) for x in path.split("/"))


def short_error(e: BaseException) -> str:
    """이벤트 표에 남길 예외 문장: 주소의 user:pw@, 질의(?…)와 조각(#…)을 지우고 200자로 자른다."""
    msg = re.sub(r"(?<=://)[^/\s?#]*@", "", str(e))  # 마지막 @까지(redact_path의 rpartition과 같게), 질의로 넘어가지 않게
    msg = re.sub(r"[?#]\S*", lambda m: m.group(0)[0] + "…", msg)
    return f"{type(e).__name__}: " + msg[:200]


def public_down(resp: dict) -> bool:
    """공개 API가 답하지 못함(연결 오류·시간 초과·5xx·429). 404나 내용 없는 응답은 채널 쪽 사정이라 넣지 않는다."""
    st = resp.get("status") or 0
    return "error" in resp or st == 429 or st >= 500


def clean_followings(lst) -> list[dict]:
    """팔로잉 목록 검사: dict이고 id가 채널 ID(32자리 16진수)인 항목만 {id, name, open}으로 남긴다."""
    if not isinstance(lst, list):
        raise TypeError("followings list")
    return [{"id": x["id"], "name": str(x.get("name") or ""), "open": bool(x.get("open"))}
            for x in lst if isinstance(x, dict) and isinstance(x.get("id"), str) and _CHANNEL_ID.fullmatch(x["id"])]


def poc_running(data_dir: Path) -> bool:
    try:
        cur = json.loads((data_dir / "poc" / "current.json").read_text())
        cmd = Path(f"/proc/{int(cur['pid'])}/cmdline").read_bytes()
        stat = Path(f"/proc/{int(cur['pid'])}/stat").read_text().split()
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False
    return b"chzzk_log_ssalmuk.poc" in cmd and stat[2] != "Z"  # pid가 다른 프로세스에 다시 쓰였거나 좀비면 아님


def cookie_stamp(data_dir: Path) -> str | None:
    """지금 쓰는 쿠키를 구별하는 값(저장 시각). 값 자체는 쓰지 않는다."""
    st = cookies.status(data_dir)
    return st.get("saved_at") if st.get("present") else None


class Restart(Exception):
    """Chrome을 다시 띄워야 한다. planned면 고장이 아니라 계획한 재시작(메모리 정리, 새 쿠키)."""

    def __init__(self, why: str, planned: bool = False):
        super().__init__(why)
        self.planned = planned


class Leave(Exception):
    """시청을 그만두고 바깥 루프로 돌아간다(방송 종료, 멈춤, 설정 변경, 로그인 문제)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Switch(Exception):
    """다른 채널로 옮긴다(같은 Chrome)."""

    def __init__(self, target: str, reason: str):
        super().__init__(f"{reason} → {target}")
        self.target = target
        self.reason = reason


class Watcher:
    """상시 시청기. 다른 프로그램이 핵심으로 가져다 쓸 때는 키워드 인자로 바꾼다(기본값이면 단독 앱과 같다).

    - notifier: 알림 객체. None이면 데이터 폴더의 Notifier를 만든다. 넣는 객체는 `async send(kind, text) -> dict`
      (값에 "ok"가 있으면 보냄, 설정이 없으면 {"skipped": "not_configured"}. 예외를 내지 않는다),
      `configured() -> bool`, `public() -> dict`를 갖춰야 한다. 같은 종류 30분 묶음은 Notifier 안에 있으므로
      넣는 객체가 직접 한다.
    - config_writable: False면 config.json을 쓰지 않는다. 설정 파일은 바깥이 쓰고 apply_config로 알린다.
      설정 저장·멈춤 저장은 ConfigReadOnly를 내고, 고정은 메모리로만 바꾸며, 찾은 채널 이름은 found_names에 둔다.
    - daily_summary_loop / follow_show_loop: False면 start()가 일일 요약 루프·표시용 팔로우 확인 루프를 띄우지 않는다.
    """

    def __init__(self, data_dir: Path, store: Store, *, notifier: Any = None, config_writable: bool = True,
                 daily_summary_loop: bool = True, follow_show_loop: bool = True,
                 live_hint: Callable[[str], dict | None] | None = None):
        self.data = data_dir
        self.store = store
        self.notifier = notifier if notifier is not None else Notifier(data_dir)
        self.config_writable = config_writable
        self.run_daily = daily_summary_loop
        self.run_follow_show = follow_show_loop
        self.live_hint = live_hint
        self.found_names: dict[str, str] = {}      # 설정 파일을 쓰지 않을 때 찾은 수집 그룹 채널 이름(채널 ID → 이름)
        self.external_hold: str | None = None      # 바깥 프로그램이 건 멈춤의 사유(설정에 남지 않는다). None이면 없음
        # 설정은 엄격하게 읽는다. 깨진 파일이면 기본값(수집 그룹 없음)으로 돌되 그 값을 "정상값"으로 치지 않아
        # 저장(update)이 기본값으로 덮어쓰지 않게 한다(cfg_good=False면 저장은 ConfigUnreadable → 화면 409)
        self.cfg_unreadable = False              # 지금 설정 파일을 읽지 못한다(상태 경고)
        self.cfg_good = True                     # 설정 파일을 한 번이라도 정상으로 읽었다(self.cfg가 정상값)
        self.cfg_error: str | None = None
        try:
            self.cfg = Config.load(data_dir, strict=True)
        except ConfigUnreadable as e:
            self.cfg = Config()  # 기본값(수집 그룹 없음)
            self.cfg.validate()
            self.cfg_good = False
            self._config_broken(e)
        self.state = "STARTING"
        self.detail = ""
        self.since = now_iso()
        self.wake = asyncio.Event()
        self.kick_gen = 0       # 사용자 요청(설정·멈춤·고정·쿠키)으로 깨운 횟수. 루프 스레드에서만 올린다
        self.cycle_gen = 0      # 이번 순환(또는 시청 루프의 이번 바퀴)이 이미 반영한 kick_gen
        self.recheck_gen = 0    # "바로 다시 확인"(고정·수집 채널 바꿈) 요청 횟수. check_live가 도중에 온 요청을 지우지 않게
        self.commands: asyncio.Queue = asyncio.Queue()
        self.cfg_changed = False
        self.cookies_changed = False
        self.tab: Tab | None = None
        self.chrome_busy = 0   # Chrome을 띄우기 시작해 다 닫을 때까지 1 이상(tab보다 넓다. wait_released가 본다)
        self.version = None                      # 설치된 Chrome(--version)
        self.sandbox: dict = {"requested": browser.sandbox_requested(), "active": None, "detail": "Chrome을 띄우기 전"}
        self.chrome_seen: str | None = None      # 실제로 띄운 Chrome이 알려 준 판
        self.cur: str | None = None              # 지금 보는 채널
        self.pin: str | None = self.cfg.pin or None  # 사용자가 고른 채널(방송 중이면 우선). 설정 파일에 남는다
        self.force: str | None = None            # 다음 판단에서 옮길 채널(after_claim 전환)
        self.pending_better: str | None = None   # after_claim으로 기다리는 더 높은 순위 채널
        self.inactive_until: dict[str, float] = {}
        self.sim_offline: dict[str, float] = {}  # 시험: 방송이 끝난 것처럼 다룰 채널 → 끝 시각
        self.sim_no_accrual_until = 0.0          # 시험: 이 시각까지 5분 적립을 감춘다(감지기 시험)
        self.live: dict[str, str | None] = {}    # 채널 → OPEN | CLOSE | None
        self.live_info: dict[str, dict] = {}
        self.live_at: float = 0.0                # 판단용 확인 시각. 0으로 되돌려 "바로 다시 확인"을 알리기도 한다
        self.live_checked: float = 0.0           # 판단용 확인(check_live)을 실제로 한 때. 되돌리지 않는다(표시 나이 제한용)
        self.follow_ids: list[str] = []   # 시청 후보로 쓰는 팔로잉(앞 FOLLOW_MAX개)
        self.follow_list: list[dict] = []  # 받은 팔로잉 전체(팔로우 목록 순서) [{id, name, open}]
        self.follow_list_at: str | None = None  # 팔로잉 목록을 받은 시각
        self.follow_all: set[str] = set()  # 받은 팔로잉 전체(일일 요약 범위)
        self.follow_known = False          # 팔로잉 목록을 한 번이라도 받았는가(캐시 포함)
        self.follow_names: dict[str, str] = {}
        self.follow_at: float = 0.0
        self.follow_live: set[str] = set()
        self.follow_live_at: float = 0.0
        self.follow_public_at: float = 0.0
        self.follow_show_at: float = 0.0       # 표시용 팔로우 방송 확인 회차를 시작한 때(Chrome이 꺼진 동안)
        self.follow_show_done: float = 0.0     # 표시용 확인 회차를 끝까지 마친 때(설정 탭 "방송 상태 확인" 시각)
        self.view_at: float | None = None      # 설정 탭이 팔로우 목록을 마지막으로 읽은 때(monotonic). 없으면 아무도 안 봄
        self.show_wake = asyncio.Event()       # 오래된 상태에서 화면이 열리면 표시용 확인 루프를 tick 전에 깨운다
        self.loop: asyncio.AbstractEventLoop | None = None  # start()가 잡는다(웹 스레드에서 깨울 때 씀)
        self.login_block: str | None = None      # 로그인이 안 된 쿠키의 저장 시각
        self.session_id: int | None = None
        self.session_started: float | None = None
        self.session_wall: float | None = None   # 세션을 연 벽시계 시각(물려받은 1시간 보상 나이의 하한)
        self.last_amount: int | None = None
        self.hour_anchor: str | None = None      # 1시간 카운터의 기준(시청 시작 또는 마지막 1시간 보상)
        self.hour_fail = 0
        self.just_claimed = False
        self.selector_broken = False
        self.last_t: float | None = None
        self.quality_tries = 0
        self.maintenance_pending = False
        self.claim_tries: dict[str, int] = {}
        self.recover: dict = {"level": 0, "since": None, "count": 0, "last": None}
        self.restarts = 0
        self.switches = 0
        self.balances_at = 0.0
        self.balances_last: dict[str, dict] = {}  # 마지막 balances {채널: {amount, active, name}}(관리 화면 표시)
        self.accrual = Accrual()                 # 적립 정지 감지(동시 시청 등)
        self.acc_tick_at: float | None = None
        self.prev_hour_claim: dict | None = None # 직전 조회에서 보인 1시간 보상(외부 수령 판단)
        self.hour_seen_at: float | None = None   # 1시간 보상이 처음 보인 때(보류 시험)
        self.power_active: bool | None = None
        self.clicked_claims: dict[str, float] = {}  # 우리가 누른 1시간 보상 claimId → 누른 때
        self.hour_recorded: set[str] = set()         # 1시간 금액을 이미 적은 claimId(한 보상에 한 번)
        self.hour_amount_pending: tuple[str, str, dict] | None = None  # 목록은 빠졌는데 금액이 아직 안 바뀐 보상
        self.hour_pending_polls = 0              # 위 보상의 금액을 몇 번 더 기다릴지
        self.inherited_claims: set[str] = set()  # 세션을 시작할 때 이미 목록에 있던 1시간 보상(다른 세션 몫일 수 있음)
        self.hour_not_here: set[str] = set()     # 버튼이 이 탭에 없다고 한 번 기록한 보상
        self.hour_first_seen: dict[str, float | None] = {}  # 1시간 보상 claimId → 처음 본 시각(세션 시작 때 이미 있었으면 None=모름)
        self.elsewhere_notified: dict[str, float] = {}       # "다른 기기에서 받으세요"를 보낸 claimId(채널을 옮겨도 남긴다)
        self.elsewhere_retry: dict[str, tuple[int, float]] = {}  # 보내지 못한 claimId → (시도 수, 다음 시도 시각)
        self.elsewhere_sending: set[str] = set()             # 보내는 중인 claimId(30초 조회와 겹쳐 두 번 보내지 않게)
        self.elsewhere_tasks: set[asyncio.Task] = set()
        self.acc_baseline: int | None = None     # 적립 정지 회차가 열릴 때의 잔액 기록 id
        self.capture: dict | None = None         # JSON으로 나가는 요약만(작업 객체는 capture_task)
        self.capture_task: asyncio.Task | None = None
        self.info: dict = {"channel": {}, "live": {}, "balance": None, "tier": None, "multiplier": 1.0,
                           "video": {}, "media_kbps": None, "ad": False, "quality": None, "login": None,
                           "last_poll": None, "shot_at": None}
        self.poc_pause = False
        self.poc_pause_at = 0.0
        self.cookie_unreadable = False           # 쿠키 저장 파일을 못 읽는다고 알렸다(경고는 한 번)
        self.profile_busy: set[str] = set()      # 쓰는 Chrome이 있어 쿠키 저장소 지우기를 미룬다고 알린 프로필
        self.task: asyncio.Task | None = None
        self.daily_task: asyncio.Task | None = None
        self.show_task: asyncio.Task | None = None
        self.state_dir = data_dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._load_follow_cache()

    # ---- 바깥에서 부르는 것 ----

    def status(self) -> dict:
        """시청 탭용. 후보(candidates)는 수집 그룹 → 3순위 팔로우 순서다. 팔로우 목록 전체는 channels_view().
        후보의 rank는 그룹이면 설정 순서, 3순위면 서버 판단 순서의 번호(건너뛰는 채널은 None)."""
        eta = None
        if self.hour_anchor and self.state in ("WATCHING", "RECOVERING"):
            eta = (datetime.fromisoformat(self.hour_anchor) + timedelta(minutes=60)).isoformat(timespec="seconds")
        now = time.time()
        group = {c["id"]: i + 1 for i, c in enumerate(self.cfg.channels)}
        third = self.third_ranks(now)
        cands, seen = [], set()
        for cid in [c["id"] for c in self.cfg.channels] + (self.follow_ids if self.cfg.include_followings else []):
            if cid in seen:
                continue
            seen.add(cid)
            row = self.channel_row(cid, now)
            row.update(tier="group" if cid in group else "follow", following=cid not in group,
                       rank=group.get(cid) or third.get(cid), sim_offline=self.sim_offline.get(cid, 0) > now)
            cands.append(row)
        info = dict(self.info)
        if self.cur:  # 시청자 수는 방송 중일 때만, 꺼졌으면 0, 상태를 모르면(오래된 확인·멈춤·시간대 밖 등) 내지 않는다
            cur_live = info.get("live") or {}
            lv = self.live_of(self.cur, now)
            info["live"] = {**cur_live, "viewers": None if lv is None else chzzk.viewers_of(lv, cur_live.get("viewers"))}
        return {
            "state": self.state, "detail": self.detail, "since": self.since, "config": self.cfg.public(),
            "current": self.cur, "watching": self.watching_now(),
            "current_name": self.cfg.name_of(self.cur or "") or self.found_names.get(self.cur or "")
            or self.follow_names.get(self.cur or "")
            or (self.info.get("channel") or {}).get("name"),
            "pin": self.pin, "pin_info": self.channel_row(self.pin, now) if self.pin else None,
            "pending_better": self.pending_better, "candidates": cands,
            "live_checked_at": datetime.fromtimestamp(self.live_at, KST).isoformat(timespec="seconds") if self.live_at else None,
            "info": info, "hour_anchor": self.hour_anchor, "hour_eta": eta,
            "selector_broken": self.selector_broken, "hour_fail": self.hour_fail,
            "recover": self.recover, "restarts": self.restarts, "switches": self.switches, "chrome": self.version,
            "chrome_version": self.chrome_seen or self.version,
            "attaches": self.tab.attaches if self.tab else None,
            "session": {"id": self.session_id,
                        "minutes": round((time.monotonic() - self.session_started) / 60, 1) if self.session_started else None},
            "today": self.store.gained_today(), "poc_pause": self.poc_pause,
            "login_block": self.login_block, "capture": self.capture, "accrual": self.accrual.public(time.monotonic()),
            "memory_mb": container_memory_mb(), "notify": self.notifier.public(), "sandbox": dict(self.sandbox),
            "config_error": self.cfg_error, "hold_reason": self.external_hold, "found_names": dict(self.found_names),
        }

    def live_of(self, cid: str, now: float | None = None) -> str | None:
        """관리 화면에 내는 방송 상태. 판단(check_live)에서 LIVE_STALE_SEC 안에 본 값이 먼저이고, 판단 밖이거나
        판단이 오래됐으면 최근(LIVE_STALE_SEC 안) 확인한 표시용 값, 그것도 없으면 None(확인 못 함).
        멈춤·PoC·시간대 밖·채널 없음·로그인 필요처럼 판단을 쉬는 동안 몇 시간 전 상태를 내지 않게 한다.
        지금 보는 채널은 판단 확인이 한 번 실패해도(None) 최근에 본 값을 낸다. 시청은 그대로 이어지므로(choose가 지금
        채널의 실패를 종료로 보지 않음) 방송 중인데 시청자 0으로 보이지 않게 한다. 다른 채널의 실패는 그대로 모름이다."""
        now = now or time.time()
        if cid in self.live and now - self.live_checked < LIVE_STALE_SEC:
            v = self.live[cid]
            if v is not None or cid != self.cur:
                return v
        li = self.live_info.get(cid) or {}
        if li.get("at") and now - li["at"] < LIVE_STALE_SEC:
            return li.get("status")
        return None

    def channel_row(self, cid: str, now: float | None = None, balances: dict | None = None) -> dict:
        """관리 화면에 내는 채널 한 줄. 시청자 수는 방송 중(OPEN)일 때만, 꺼졌으면 0, 상태를 모르면 None.
        inactive는 표시용(통나무 꺼짐 배지, 잔액 API active=false 포함), inactive_until은 판단에서 건너뛰는 동안의 끝 시각.
        balances를 주면 그 잔액 표를 쓴다(웹 스레드는 공유 상태 balances_last에 쓰지 않는다)."""
        now = now or time.time()
        li = self.live_info.get(cid) or {}
        live = self.live_of(cid, now)
        bal = (self.balances_last if balances is None else balances).get(cid) or {}
        skip = self.inactive_until.get(cid, 0)
        return {"id": cid, "name": self.cfg.name_of(cid) or self.found_names.get(cid) or self.follow_names.get(cid)
                or li.get("name") or "",
                "live": live, "title": li.get("title") if live == "OPEN" else None,
                "viewers": None if live is None else chzzk.viewers_of(live, li.get("viewers")),
                "inactive": skip > now or bal.get("active") is False,
                "inactive_until": skip if skip > now else None,
                "balance": bal.get("amount")}

    def watching_now(self) -> bool:
        """관리 화면 "지금 보는 채널"·"보는 중": 그 채널을 보고 있거나(탭이 있고 WATCHING·RECOVERING)
        그 채널로 Chrome을 띄우거나 옮기는 중(STARTING)일 때만. 떠난 뒤에도 cur에는 마지막 채널이 남는다
        (시청 탭 카드·치지직 링크·PoC 기본값이 쓴다)."""
        if not self.cur:
            return False
        if self.state == "STARTING":
            return True
        return self.tab is not None and self.state in ("WATCHING", "RECOVERING")

    def third_ranks(self, now: float | None = None) -> dict[str, int]:
        """3순위 번호(1부터): 서버가 판단에 쓰는 순서(scheduler.candidates)에서 수집 그룹 뒤에 오는 팔로우 채널의 순번.
        3순위를 켰는지와 상관없이 낸다(켜면 이 순서 그대로 본다). 앞 FOLLOW_MAX개 밖과 통나무가 꺼져 건너뛰는
        동안(inactive_until)의 채널은 번호가 없다. 잔액 API의 active=false만으로는 건너뛰지 않는다(시청 동작과 같게)."""
        group = {c["id"] for c in self.cfg.channels}
        order = scheduler.candidates(self.cfg.channels, self.follow_ids, self.inactive_until, now or time.time())
        return {cid: i + 1 for i, cid in enumerate(c for c in order if c not in group)}

    def skipped_inactive(self, cid: str | None) -> bool:
        """통나무가 꺼져 판단에서 건너뛰는 동안인가(inactive_until)."""
        return bool(cid) and self.inactive_until.get(cid, 0) > time.time()

    def pin_target(self) -> str | None:
        """판단에 쓰는 고정 채널. 통나무가 꺼져 건너뛰는 동안은 고정을 따르지 않는다(열었다 닫기를 되풀이하지 않게)."""
        if self.pin and self.inactive_until.get(self.pin, 0) <= time.time():
            return self.pin
        return None

    def channels_view(self) -> dict:
        """설정 탭 "통나무 수집 채널": 팔로우 목록 전체, 수집 그룹, 고정 채널. 쿠키·토큰은 없다."""
        now = time.time()
        bal = self.balances_last  # 웹 스레드: 참조를 한 번만 읽고 쓰지 않는다(대입은 루프의 snapshot_balances만)
        if not bal:  # 이 프로세스에서 아직 잔액을 받지 못했다: 마지막 기록(보유량만)을 이번 응답에만 쓴다
            last = self.store.latest_balances()
            bal = {c: {"amount": int(v or 0)} for c, v in last["data"].items()} if last else {}
        third = self.third_ranks(now)
        group = [{**self.channel_row(c["id"], now, bal), "following": c["id"] in self.follow_all, "rank": i + 1}
                 for i, c in enumerate(self.cfg.channels)]
        follows = [{**self.channel_row(x["id"], now, bal), "index": i, "rank": third.get(x["id"])}
                   for i, x in enumerate(self.follow_list)]
        iso = lambda t: datetime.fromtimestamp(t, KST).isoformat(timespec="seconds") if t else None  # noqa: E731
        return {"follow_known": self.follow_known, "follow_at": self.follow_list_at, "follow_max": FOLLOW_MAX,
                "follow_checked_at": iso(max(self.follow_live_at, self.follow_show_done)),
                "live_checked_at": iso(self.live_at),
                "max_channels": MAX_CHANNELS, "include_followings": self.cfg.include_followings,
                "current": self.cur, "watching": self.watching_now(),
                "pin": self.pin, "pin_info": self.channel_row(self.pin, now, bal) if self.pin else None,
                "group": group, "follows": follows}

    def note_view(self) -> None:
        """설정 탭이 팔로우 목록을 읽었다(GET /api/channels. 웹 스레드에서 부른다). 표시용 확인은 이때부터
        FOLLOW_VIEW_SEC 동안만 돈다. Chrome이 꺼져 있고 마지막 회차가 FOLLOW_PUBLIC_SEC보다 오래됐으면
        60초 tick을 기다리지 않게 루프를 깨운다. 깨우기만 하고 실제 실행은 루프 태스크 하나가 하며,
        5분 상한은 refresh_follow_show가 지킨다. 다른 스레드에서 asyncio.Event를 바로 건드리지 않는다."""
        self.view_at = time.monotonic()
        if self.tab is None and time.time() - self.follow_show_at >= FOLLOW_PUBLIC_SEC:
            self._wake(self.show_wake, user=False)

    def _config_broken(self, e: Exception) -> None:
        """설정 파일을 읽지 못함을 상태에 적고 처음 한 번 오류 로그를 남긴다."""
        if not self.config_writable:  # 설정 파일은 바깥이 쓴다: 저장 안내를 하지 않는다
            tail = ("마지막 정상 설정으로 계속합니다" if self.cfg_good else
                    "정상 설정을 한 번도 읽지 못해 기본 설정(수집 그룹 없음)으로 돌고 있습니다")
            tail += ". 설정 파일을 고치면 다음 확인부터 풀립니다"
        elif self.cfg_good:
            tail = "마지막 정상 설정으로 계속합니다. 저장하면 정상 설정으로 다시 쓰고 깨진 파일은 config.json.bad-<시각>으로 남깁니다"
        else:
            tail = ("정상 설정을 한 번도 읽지 못해 기본 설정(수집 그룹 없음)으로 돌고, 설정 저장·멈춤·고정은 막습니다. "
                    "데이터 폴더의 config.json을 고치거나 지우면 다음 확인부터 풀립니다")
        self.cfg_error = f"설정 파일(config.json)을 읽지 못했습니다({e}). " + tail
        if not self.cfg_unreadable:
            self.cfg_unreadable = True
            log.error(self.cfg_error, extra={"event": "config_unreadable", "fields": {"error": str(e), "fallback": self.cfg_good}})

    def read_config(self) -> Config:
        """설정 파일을 읽는다. 파일이 깨져 읽지 못하면 기본값(수집 그룹 없음)으로 돌지 않고 마지막 정상값으로 계속한다."""
        try:
            cfg = Config.load(self.data, strict=True)
        except ConfigUnreadable as e:
            self._config_broken(e)
            return self.cfg
        self.cfg_unreadable, self.cfg_good, self.cfg_error = False, True, None
        return cfg

    def _fallback(self) -> Config | None:
        """Config.update에 넘길 마지막 정상값. 정상값을 한 번도 읽지 못했으면 None(기본값으로 덮어쓰지 않는다)."""
        return self.cfg if self.cfg_good else None

    def _wake(self, ev: asyncio.Event | None = None, recheck: bool = False, user: bool = True) -> None:
        """시청기를 깨운다. 웹 스레드(스레드풀에서 도는 sync 핸들러)에서 불리면 asyncio.Event를 직접 건드리지 않고
        loop.call_soon_threadsafe로 루프 스레드에 넘긴다(Event는 스레드 안전하지 않다). 루프 스레드 안이거나 루프가
        없으면(start 전·단위 시험) 바로 한다. recheck: "바로 다시 확인"(live_at=0, recheck_gen+1)을 같이 한다.
        user: 사용자 요청이다(kick_gen+1). 순환이 그 요청을 반영하기 전에 잠들려 하면 잠들지 않는다(sleep)."""
        ev = self.wake if ev is None else ev

        def fire() -> None:
            if recheck:
                self.recheck_gen += 1
                self.live_at = 0
            if user:
                self.kick_gen += 1
            ev.set()

        loop = self.loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or running is loop or loop.is_closed() or not loop.is_running():
            fire()
            return
        try:
            loop.call_soon_threadsafe(fire)
        except RuntimeError:  # 루프가 닫히는 중(종료)
            pass

    def _require_writable(self) -> None:
        if not self.config_writable:
            raise ConfigReadOnly("설정 파일을 쓰지 않게 만든 시청기입니다(바깥이 config.json을 쓰고 apply_config로 알린다)")

    def update_config(self, new: dict) -> Config:
        """설정을 검사해 저장하고(설정 파일 잠금 안에서 읽기 → 바꿈 → 쓰기) apply_config로 반영한다.
        paused·pin·channel_id·channel_name은 여기서 바꾸지 않는다(멈춤·고정은 set_paused·set_pin).
        설정 파일을 쓰지 않게 만든 시청기면 ConfigReadOnly를 낸다."""
        self._require_writable()
        seen: dict = {}

        def apply(cfg: Config) -> None:
            seen["old"] = copy.deepcopy(cfg)  # 잠금 안에서 파일에서 읽은 값(바꾸기 전)
            for k, v in new.items():
                if hasattr(cfg, k) and k not in ("paused", "channel_id", "channel_name", "pin"):
                    setattr(cfg, k, v)
            cfg.validate()

        cfg = Config.update(self.data, apply, fallback=self._fallback())
        log.info("설정 변경", extra={"event": "config", "fields": {k: v for k, v in new.items()}})
        self.apply_config(seen["old"], cfg, log_change=False)
        return cfg

    def apply_config(self, old: Config, new: Config, log_change: bool = True) -> None:
        """설정이 old에서 new로 바뀌었음을 반영한다. 저장은 하지 않는다(설정 파일이 정본이다).
        바깥이 config.json을 직접 고쳤으면 고친 뒤에 이것을 부른다. 파일을 고치지 않고 부르면 다음 순환이
        파일을 다시 읽어 되돌린다. old는 부르는 쪽이 가진 바꾸기 전 값이다(self.cfg는 순환마다 파일값으로 바뀐다).
        - mode·quality가 바뀌면 Chrome을 다시 띄운다(cfg_changed).
        - 볼 채널이 바뀔 수 있으면(채널·팔로우 포함·선점·시간대) 바로 다시 확인한다.
        - pin이 바뀌면 고정을 옮기고(set_pin과 같은 기록·로그), paused가 바뀌면 멈춤·재개 로그를 남긴다.
        - 그 밖의 값(알림 켜기, 간격, 음량 등)은 self.cfg에서 바로 읽으므로 바꿔 끼우는 것으로 반영된다.
        깨우기는 바뀐 것이 없어도 한 번 한다(사용자 요청으로 친다)."""
        self.cfg = new

        def key(c: Config) -> tuple:
            return ([x["id"] for x in c.channels], c.mode, c.quality, c.include_followings, c.preempt, c.active_hours,
                    c.pin_switch)
        before, after = key(old), key(new)
        restart = (after[1], after[2]) != (before[1], before[2])
        if restart:
            self.cfg_changed = True     # Chrome을 다시 띄운다
        recheck = after != before and not restart  # 볼 채널이 바뀔 수 있으면 다음 확인에서 바로 다시 고른다
        if log_change:
            changed = sorted(f for f in asdict(new) if getattr(old, f) != getattr(new, f))
            log.info("설정 반영", extra={"event": "config_applied", "fields": {"changed": changed}})
        if old.pin != new.pin:
            cid = new.pin or None
            self.pin = cid
            self.store.add_event("pin", cid, cleared=cid is None)
            log.info(f"채널 고정 {cid or '풀림'}", extra={"event": "pin"})
            recheck = True
        if old.paused != new.paused:
            log.info("일시정지" if new.paused else "재개", extra={"event": "pause" if new.paused else "resume"})
        self._wake(recheck=recheck)

    def set_paused(self, paused: bool) -> None:
        """사용자 멈춤을 설정 파일에 저장한다(다시 띄워도 남는다). 설정 파일을 쓰지 않게 만든 시청기면 ConfigReadOnly를
        낸다(메모리로만 바꾸면 순환이 파일값으로 되돌린다. 바깥은 set_external_hold를 쓰거나 파일을 고친다)."""
        self._require_writable()

        def apply(cfg: Config) -> None:
            cfg.paused = paused
        self.cfg = Config.update(self.data, apply, fallback=self._fallback())
        log.info("일시정지" if paused else "재개", extra={"event": "pause" if paused else "resume"})
        self._wake()

    def set_pin(self, cid: str | None) -> None:
        """고정을 설정 파일에 저장하고(다시 띄워도 남는다) 바로 다시 확인한다. 저장하지 못하면(ConfigUnreadable) 바꾸지 않는다.
        설정 파일을 쓰지 않게 만든 시청기면 저장하지 않고 이 프로세스 안에서만 고정한다(self.cfg.pin은 파일값 그대로)."""
        if self.config_writable:
            def apply(cfg: Config) -> None:
                cfg.pin = cid or ""
            saved = Config.update(self.data, apply, fallback=self._fallback())
            self.cfg.pin = saved.pin  # 마지막 정상값에도 남겨 둔다(깨진 파일을 정상값으로 다시 쓸 때 고정이 사라지지 않게)
            self.pin = saved.pin or None
        else:
            self.pin = cid or None
        self.store.add_event("pin", cid, cleared=cid is None)   # 깨우기보다 먼저 남긴다
        log.info(f"채널 고정 {cid or '풀림'}", extra={"event": "pin"})
        self._wake(recheck=True)

    def set_external_hold(self, reason: str | None) -> None:
        """바깥 프로그램이 시청을 멈추거나(reason) 푼다(None·빈 값). 사용자 멈춤(설정 paused)과 따로 두고 설정에 남기지
        않는다(프로세스를 다시 띄우면 풀린다). 둘 중 하나라도 걸려 있으면 보지 않는다. 풀었을 때 사용자 멈춤이 없으면
        다시 본다. 사유는 상태(hold_reason)·로그에 나가므로 비밀값을 넣지 않는다(앞 HOLD_REASON_MAX자만 쓴다).
        다른 스레드에서 불러도 된다. Chrome이 닫힐 때까지 기다리려면 wait_released를 쓴다."""
        reason = str(reason).strip()[:HOLD_REASON_MAX] if reason else None
        prev, self.external_hold = self.external_hold, reason or None
        if prev == self.external_hold:
            return
        if self.external_hold:
            log.info(f"바깥 요청으로 멈춤: {self.external_hold}", extra={"event": "external_hold"})
        else:
            log.info("바깥 요청 멈춤 풀림", extra={"event": "external_release"})
        self._wake()  # user=True: 한 시간 잠(PAUSED)에서도 바로 깬다

    def stop_reason(self) -> str | None:
        """시청을 멈춰야 하는 까닭(시청 루프가 바퀴마다 본다): PoC·사용자 멈춤이면 "paused", 바깥 멈춤만이면 "hold",
        없으면 None. 사용자 멈춤을 먼저 본다(순환의 PAUSED 문구와 같은 순서). PoC 중에는 설정 파일을 읽지 않는다."""
        if self.poc_pause or self.read_config().paused:
            return "paused"
        if self.external_hold:
            return "hold"
        return None

    async def wait_released(self, timeout: float = 60) -> bool:
        """시청 Chrome이 닫힐 때까지 기다린다(멈춤을 건 뒤 같은 계정으로 다른 것을 띄우기 전). 띄우는 중·닫는 중도
        닫히지 않은 것으로 보고, 끝으로 Chrome 프로세스가 남지 않았는지도 본다. 다 닫혔으면 True."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if self.tab is None and self.chrome_busy <= 0 and not await asyncio.to_thread(browser.chrome_running):
                return True
            await asyncio.sleep(0.5)
        return False

    def on_cookies_changed(self) -> None:
        self.cookies_changed = True
        self._wake()

    async def suspend_for_poc(self, timeout: float = 60) -> None:
        """PoC가 같은 계정으로 Chrome을 띄우기 전에 시청을 멈춘다."""
        self.poc_pause = True
        self.poc_pause_at = time.monotonic()
        self._wake()
        t0 = time.monotonic()
        while self.tab is not None and time.monotonic() - t0 < timeout:
            await asyncio.sleep(0.5)

    def resume_after_poc(self) -> None:
        self.poc_pause = False
        self._wake()

    async def command(self, name: str, **kw) -> dict:
        fut = asyncio.get_running_loop().create_future()
        await self.commands.put((name, kw, fut))
        self.wake.set()
        return await asyncio.wait_for(fut, timeout=120)

    def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.task = asyncio.create_task(self.run(), name="watcher")
        if self.run_daily:
            self.daily_task = asyncio.create_task(self.daily_loop(), name="daily")
        if self.run_follow_show:
            self.show_task = asyncio.create_task(self.follow_show_loop(), name="follow_show")

    async def stop(self) -> None:
        for t in (self.task, self.daily_task, self.show_task):
            if t:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        await self.close_browser("shutdown")

    # ---- 상태·알림 ----

    def set_state(self, state: str, detail: str = "") -> None:
        if state != self.state:
            log.info(f"상태 {self.state} → {state}", extra={"event": "state", "fields": {"detail": detail}})
            self.store.add_event("state", self.cur, state=state, prev=self.state, detail=detail)
            self.state = state
            self.since = now_iso()
        self.detail = detail

    def notify(self, kind: str, text: str) -> None:
        asyncio.create_task(self.notifier.send(kind, f"[chzzk-log-ssalmuk] {text}"))

    def ch_label(self, cid: str | None) -> str:
        if not cid:
            return "-"
        return (self.cfg.name_of(cid) or self.found_names.get(cid) or self.follow_names.get(cid)
                or (self.live_info.get(cid) or {}).get("name") or cid[:8])

    async def sleep(self, sec: float, catch_up: bool = True) -> None:
        """sec 동안 쉬되 명령·설정 변경이 오면 일찍 깬다. 이번 순환이 설정을 읽은 뒤에 온 사용자 요청(kick_gen)이
        있으면 잠들지 않는다(clear가 그 깨우기를 지워 멈춤을 풀어도 최대 1시간 PAUSED에 머무는 일을 막는다).
        Chrome이 죽었다는 깨우기(_mark_dead)는 요청으로 세지 않아 오류 뒤 쉬는 시간을 줄이지 않는다.
        catch_up=False(시청 루프): 이미 온 요청은 다음 바퀴가 보므로 따라잡지 않고 지금까지의 요청을 반영한 것으로 친다.
        이것을 빼면 요청이 한 번만 와도 그 뒤 모든 sleep이 바로 돌아가 시청 루프가 쉬지 않고 돈다."""
        self.wake.clear()
        if not catch_up:
            self.cycle_gen = self.kick_gen
        if not self.commands.empty() or self.kick_gen != self.cycle_gen:
            return
        try:
            await asyncio.wait_for(self.wake.wait(), timeout=sec)
        except asyncio.TimeoutError:
            pass

    # ---- 바깥 루프 ----

    async def run(self) -> None:
        backoff = 30
        self.version = await asyncio.to_thread(browser.chrome_version)
        while True:
            try:
                await self.cycle()
                backoff = 30
            except asyncio.CancelledError:
                raise
            except Exception as e:
                no_sandbox = isinstance(e, browser.SandboxError)
                if no_sandbox:  # 설정 문제라 추적은 남기지 않는다
                    log.error(str(e), extra={"event": "sandbox_unavailable"})
                else:
                    log.exception("시청 루프 예외", extra={"event": "crash"})
                if self.recover["level"]:
                    self.store.add_event("recover_failed", self.cur, steps=self.recover.get("steps"))
                    self.notify("recover_failed", f"재생 복구 실패({self.ch_label(self.cur)}). {backoff}초 뒤 처음부터 다시 시작합니다.")
                    self.recover.update(level=0, since=None)
                self.store.add_event("error", self.cur, error=short_error(e))
                await self.close_browser("error")
                self.set_state("ERROR", f"{e} ({backoff}초 뒤 다시 시도)" if no_sandbox
                               else f"{type(e).__name__}. {backoff}초 뒤 다시 시작")
                await self.drain_commands("오류 상태입니다")
                await self.sleep(backoff)
                backoff = min(backoff * 2, 600)

    async def cycle(self) -> None:
        gen = self.cycle_gen = self.kick_gen
        self.cfg = self.read_config()
        self.cfg_changed = False
        if self.tab is None:
            self.cookies_changed = False  # Chrome을 띄울 때 지금 쿠키를 읽는다
            if self.forget_login():  # 남은 Chrome을 껐다. 프로필이 풀리면 이번 순환에서 지운다
                await asyncio.sleep(STALE_CHROME_WAIT)
                self.forget_login(kill=False)
        await self.drain_commands(None)
        if self.poc_pause and time.monotonic() - self.poc_pause_at > 30 and not poc_running(self.data):
            self.poc_pause = False  # PoC가 끝났다
            log.info("PoC가 끝나 시청을 다시 시작", extra={"event": "poc_done"})
        if self.poc_pause or poc_running(self.data):
            await self.close_browser("poc")
            self.set_state("PAUSED", "PoC 시험이 도는 동안 멈춤")
            await self.sleep(10)
            return
        if self.cfg.paused:
            await self.close_browser("paused")
            self.set_state("PAUSED", "사용자가 멈춤")
            await self.sleep(3600)
            return
        if self.external_hold:
            await self.close_browser("hold")
            self.set_state("PAUSED", f"바깥 요청으로 멈춤: {self.external_hold}")
            await self.sleep(3600)
            return
        if not self.cfg.channels and not (self.cfg.include_followings and self.follow_ids) and not self.pin:
            await self.close_browser("no_channel")
            self.set_state("IDLE", "설정에 채널이 없습니다")
            await self.sleep(3600)
            return
        if not scheduler.in_active_hours(datetime.now(KST), self.cfg.active_hours):
            await self.close_browser("hours")
            self.set_state("IDLE", f"활성 시간대({self.cfg.active_hours}) 밖")
            await self.sleep(60)
            return
        order = self.order()
        await self.check_live(order, watching=self.tab is not None)
        if self.kick_gen != gen:  # 확인하는 사이 사용자가 고정·설정을 바꿨다: 옛 목록으로 고르지 않고 바로 다시 돈다
            return
        dec = scheduler.choose(order, self.live, self.cur if self.tab else None, self.cfg.preempt, self.pin_target(),
                               pin_switch=self.cfg.pin_switch)
        if self.force and self.live.get(self.force) == "OPEN":
            dec = scheduler.Decision(self.force, "preempt")
        self.force = None
        self.pending_better = dec.better if dec.reason == "pending" else None
        reason = dec.reason
        if reason == "removed" and self.tab is not None and self.skipped_inactive(self.cur):
            reason = "inactive"  # 잔액 조회가 통나무 꺼짐을 알려 건너뛴다(사용자가 목록에서 뺀 것이 아님)
            self.store.add_event("inactive", self.cur, source="balances", status=self.live.get(self.cur))
        if dec.target is None:
            removed = reason == "removed"  # 보던 채널이 목록 밖으로 빠졌고 다른 방송은 없다(방송 종료 아님)
            await self.close_browser(reason if reason in ("removed", "inactive") else "offline")
            failed = order and all(self.live.get(c) is None for c in order)
            self.set_state("IDLE", "방송 상태를 읽지 못함" if failed else
                           "보던 채널이 수집 목록에서 빠짐 · 방송을 기다리는 중" if removed else
                           "보던 채널의 통나무 파워가 꺼져(잔액 기준) 건너뜀 · 방송을 기다리는 중" if reason == "inactive"
                           else "방송을 기다리는 중")
            await self.sleep(self.cfg.idle_check_sec)
            return
        values = cookies.load(self.data)
        if values is None:
            await self.close_browser("no_cookie")
            self.set_state("LOGIN_REQUIRED", "저장된 쿠키가 없습니다. 쿠키 탭에서 올리세요")
            self.notify("login", "저장된 쿠키가 없습니다. 관리 화면 쿠키 탭에서 올려 주세요.")
            await self.sleep(LOGIN_RETRY_SEC)
            return
        if self.login_block and self.login_block == cookie_stamp(self.data):
            await self.close_browser("login")
            self.set_state("LOGIN_REQUIRED", "로그인이 안 되는 쿠키입니다. 새 쿠키를 올리면 바로 다시 시작합니다")
            await self.sleep(3600)
            return
        self.login_block = None
        try:
            if self.tab is None:
                await self.open_watch(values, dec.target)
            elif self.cur != dec.target:
                await self.switch_to(dec.target, reason)
            await self.watch_loop()
        except Switch as e:
            try:
                await self.switch_to(e.target, e.reason)
            except Restart as r:
                await self._restart(r)
            except Leave as lv:
                await self._leave(lv)
        except Restart as e:
            await self._restart(e)
        except Leave as e:
            await self._leave(e)

    async def _restart(self, e: Restart) -> None:
        self.restarts += 1
        if not self.recover["level"] and not e.planned:  # Chrome이 죽은 경우도 복구 시간을 잰다
            self.recover.update(level=3, since=time.monotonic(), count=self.recover["count"] + 1,
                                steps=[{"at": now_iso(), "step": "restart", "why": str(e)}])
        log.warning(f"Chrome 재시작: {e}", extra={"event": "restart"})
        await self.close_browser("restart", keep_session=True)

    async def _leave(self, e: Leave) -> None:
        cid = self.cur
        await self.close_browser(e.reason)
        if e.reason == "login":
            self.login_block = cookie_stamp(self.data)
            self.notify("login", "네이버 로그인이 풀렸습니다. 관리 화면 쿠키 탭에서 새 쿠키를 올려 주세요.")
        elif e.reason == "no_cookie":
            self.notify("login", "저장된 쿠키가 지워졌습니다. 시청을 멈췄습니다.")
        elif e.reason == "inactive" and cid:
            self.inactive_until[cid] = time.time() + INACTIVE_TTL
            self.live_at = 0  # 다음 후보로 바로 넘어간다

    def forget_login(self, kill: bool = True) -> bool:
        """쿠키 저장 파일이 없으면 Chrome 프로필 폴더를 통째로 지운다(관리 화면 쿠키 지우기). 쿠키 저장소뿐 아니라
        Local Storage·IndexedDB·Cache·History 같은 로그인 흔적도 함께 없앤다. Storage.setCookies로 넣은 쿠키는
        만료일이 있어 프로필에 남는다. 로그아웃 주소는 부르지 않는다.
        Chrome이 쓰는 프로필은 건드리지 않는다. 시청기 탭이 없는데 쓰는 Chrome이 있으면(웹 프로세스가 죽기 전에 띄운
        Chrome이 로그인한 채 남음) PoC가 아닐 때 끄고 True를 돌려준다. 그 밖에는 다음 순환에서 다시 본다.
        저장 파일을 못 읽으면 쿠키가 없다고 보지 않고 아무것도 지우지 않는다. profile-poc는 PoC 프로세스가 없을 때만
        (PoC를 막 띄우는 중이어도 쿠키가 없으면 PoC는 Chrome 전에 멈추고, 쓰는 Chrome이 있으면 clear_profile이 건드리지 않는다)."""
        if self.tab is not None:
            return False
        try:
            if cookies.load(self.data) is not None:
                self.cookie_unreadable = False
                return False
        except (OSError, ValueError, AttributeError) as e:  # 권한·디렉터리·UTF-8 아님·JSON 객체 아님
            if not self.cookie_unreadable:
                self.cookie_unreadable = True
                log.warning("쿠키 저장 파일을 읽지 못해 프로필 쿠키 저장소를 지우지 않음",
                            extra={"event": "cookie_file_unreadable", "fields": {"error": type(e).__name__}})
            return False
        self.cookie_unreadable = False
        poc_proc = poc_running(self.data)
        poc = self.poc_pause or poc_proc  # PoC를 막 띄우는 중에는 남은 Chrome을 끄지 않는다
        busy = []
        for name in ("profile", "profile-poc"):
            prof = self.data / name
            if not (prof.is_dir() or prof.is_symlink()) or (name == "profile-poc" and poc_proc):
                continue
            try:
                removed = browser.clear_profile(prof)
            except OSError as e:
                log.warning(f"{name} 프로필을 지우지 못함", extra={"event": "profile_cookies_error",
                                                                 "fields": {"error": type(e).__name__}})
                continue
            if removed is None:
                busy.append(name)
                continue
            self.profile_busy.discard(name)
            if removed:
                log.info(f"쿠키가 지워져 {name} 프로필(로그인 흔적)도 지움",
                         extra={"event": "profile_cookies_cleared", "fields": {"profile": name, "files": removed}})
        if busy and kill and not poc:
            n = kill_chrome()
            if n:
                log.warning(f"쿠키가 지워져 남은 Chrome {n}개를 끔", extra={"event": "stale_chrome",
                                                                    "fields": {"profiles": busy}})
                return True
        for name in busy:
            if name not in self.profile_busy:
                self.profile_busy.add(name)
                log.info(f"{name}을 쓰는 Chrome이 있어 프로필 지우기를 미룸",
                         extra={"event": "profile_cookies_deferred", "fields": {"profile": name}})
        return False

    async def drain_commands(self, refuse: str | None) -> None:
        while not self.commands.empty():
            name, kw, fut = self.commands.get_nowait()
            if refuse is None and self.tab is not None:
                await self.commands.put((name, kw, fut))  # 시청 중이면 시청 루프가 처리한다
                return
            if not fut.done():
                fut.set_result({"ok": False, "error": refuse or "지금 시청 중이 아닙니다"})

    # ---- 후보·방송 확인 ----

    def order(self) -> list[str]:
        follows = self.follow_ids if self.cfg.include_followings else []
        return scheduler.candidates(self.cfg.channels, follows, self.inactive_until, time.time())

    async def check_live(self, order: list[str], watching: bool) -> None:
        """판단용 방송 확인. 공개 API로 하나씩 보는 순서는 고정 채널 → 지금 보는 채널(수집 그룹이거나 목록 밖일 때)
        → 수집 그룹(위부터)이다. 판단에 가장 중요한 두 채널을 먼저 본다.
        - 고정 채널은 수집 그룹·팔로우 목록 밖이어도 본다.
        - 시청 중인데 지금 채널이 목록 밖(고정을 풀었거나 그룹에서 뺌·3순위 끔·통나무 꺼짐)이면 그 채널도 본다.
          그래야 choose가 '방송 종료'가 아니라 '목록에서 빠짐'(removed)으로 판단한다.
        - 3순위 팔로우는 시청 중이면 탭 안 followings/live, 아니면 FOLLOW_PUBLIC_SEC마다 공개 API로 본다. 표시용 확인
          (refresh_follow_show)이 FOLLOW_PUBLIC_SEC 안에 본 채널은 그 값을 다시 쓰고, 다음 확인 시각은 다시 쓴 값 가운데
          가장 오래된 것에 맞춘다(판단값의 나이 상한은 그대로).
        - 공개 API가 연달아 FOLLOW_SHOW_FAILS번 답하지 못하거나(연결 오류·시간 초과·5xx·429) 한 번의 확인이
          LIVE_CHECK_BUDGET초를 넘으면 남은 채널은 부르지 않고 None(모름)으로 둔다. 키는 꼭 넣는다(지금 보는 채널의
          키가 빠지면 choose가 방송 종료로 본다). 이때는 live_checked를 고치지 않는다(관리 화면이 오래된 값을 내지 않게).
        - 확인하는 사이 고정·수집 채널 바꿈(recheck)이 오면 live_at을 0으로 남겨 다음에 바로 다시 고르게 한다.
        판단에 쓰지 않는 팔로우(그룹·3순위 밖)의 표시용 확인은 refresh_follow_show가 따로 한다."""
        now = time.time()
        gen = self.recheck_gen
        deadline = time.monotonic() + LIVE_CHECK_BUDGET
        budget = {"fails": 0, "stop": False}

        async def call(url: str) -> dict | None:
            """상한 안이면 부르고 응답을, 상한에 걸렸으면 None을 돌려준다."""
            if not budget["stop"] and time.monotonic() > deadline:
                budget["stop"] = True
                log.warning("방송 확인이 오래 걸려 남은 채널을 이번에는 건너뜀", extra={"event": "live_check_slow"})
            if budget["stop"]:
                return None
            resp = await asyncio.to_thread(public_get, url)
            if public_down(resp):
                budget["fails"] += 1
                if budget["fails"] >= FOLLOW_SHOW_FAILS:
                    budget["stop"] = True
                    log.warning("공개 API가 연달아 답하지 않아 남은 채널을 이번에는 건너뜀",
                                extra={"event": "live_check_failed"})
            else:
                budget["fails"] = 0
            return resp

        async def probe(cid: str) -> tuple[str | None, bool]:
            """(상태, 답을 받았는가)."""
            hinted = self._apply_live_hint(cid, now)
            if hinted is not None:
                return hinted, True
            resp = await call(chzzk.live_status_url(cid))
            if resp is None:
                return None, False
            return self.note_live(cid, resp, now), not public_down(resp)

        explicit = [c["id"] for c in self.cfg.channels]
        pin = self.pin_target()
        cur = self.cur if watching else None
        direct = [pin] if pin else []
        if cur and cur not in direct and (cur in explicit or cur not in order):
            direct.append(cur)
        direct += [c for c in order if c in explicit and c not in direct]
        out: dict[str, str | None] = {}
        for cid in direct:
            out[cid], answered = await probe(cid)
            if (answered and not self.cfg.name_of(cid) and not self.found_names.get(cid)
                    and not (self.live_info.get(cid) or {}).get("name")):
                resp = await call(chzzk.channel_url(cid))
                ch = chzzk.parse_channel(resp) if resp else None
                if ch and ch.get("name"):
                    self.live_info.setdefault(cid, {})["name"] = ch["name"]
                    self.save_channel_name(cid, ch["name"])
        follows = [c for c in order if c not in out]
        if follows:
            if watching and self.tab is not None and now - self.follow_live_at < FOLLOW_LIVE_SEC * 2:
                for cid in follows:
                    out[cid] = "OPEN" if cid in self.follow_live else "CLOSE"
            elif now - self.follow_public_at >= FOLLOW_PUBLIC_SEC:
                oldest = now
                for cid in follows[:FOLLOW_MAX]:
                    li = self.live_info.get(cid) or {}
                    if "status" in li and now - li.get("at", 0) < FOLLOW_PUBLIC_SEC:  # 표시용 확인이 방금 봤다
                        out[cid] = li["status"]
                        oldest = min(oldest, li["at"])
                        continue
                    out[cid], _ = await probe(cid)
                    if not budget["stop"]:
                        await asyncio.sleep(0.2)
                if not budget["stop"]:  # 상한에 걸렸으면 다음 확인에서 다시 본다
                    self.follow_public_at = oldest
            else:
                for cid in follows:
                    out[cid] = self.live.get(cid)
        if watching and self.cur and self.cur not in out:  # 위에서 다루지 못한 경우의 안전망(키를 꼭 넣는다)
            out[self.cur] = (await probe(self.cur))[0]
        for cid, until in list(self.sim_offline.items()):
            if until > now:
                out[cid] = "CLOSE"
            else:
                del self.sim_offline[cid]
        self.live = out
        done = time.time()
        self.live_at = done if self.recheck_gen == gen else 0  # 도중에 온 "바로 다시 확인"을 지우지 않는다
        if not budget["stop"]:
            self.live_checked = done
        if self.cur and self.cur in self.live_info:
            self.info["live"] = self.live_info[self.cur]

    def save_channel_name(self, cid: str, name: str) -> None:
        """수집 그룹 채널의 빈 이름을 채워 저장한다(설정 파일 잠금 안에서). 설정 파일을 읽지 못하면 쓰지 않는다.
        설정 파일을 쓰지 않게 만든 시청기면 파일·self.cfg를 건드리지 않고 found_names에 둔다(set_name과 같은 조건)."""
        if not self.config_writable:
            if name and any(c["id"] == cid and not c["name"] for c in self.cfg.channels):
                self.found_names[cid] = name[:80]
            return
        try:
            self.cfg = Config.update(self.data, lambda cfg: cfg.set_name(cid, name))
        except ConfigUnreadable:
            pass

    def _apply_live_hint(self, cid: str, now: float | None = None) -> str | None:
        """외부 방송 상태 힌트가 신선하면 live_info의 status·at만 갱신하고 상태를 돌려준다."""
        fn = getattr(self, "live_hint", None)
        if fn is None:
            return None
        try:
            hint = fn(cid)
        except Exception:
            return None
        if not isinstance(hint, dict):
            return None
        op, at = hint.get("open"), hint.get("at")
        if not isinstance(op, bool) or isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
            return None
        cur = time.time() if now is None else now
        if cur - at > LIVE_HINT_MAX_AGE or at - cur > 60:
            return None
        status = "OPEN" if op else "CLOSE"
        self.live_info[cid] = {**self.live_info.get(cid, {}), "status": status, "at": at}
        return status

    async def public_live(self, cid: str, now: float | None = None) -> str | None:
        """공개 API로 채널 하나의 방송 상태를 보고 live_info에 적는다."""
        hinted = self._apply_live_hint(cid, now)
        if hinted is not None:
            return hinted
        return self.note_live(cid, await asyncio.to_thread(public_get, chzzk.live_status_url(cid)), now)

    def note_live(self, cid: str, resp: dict, now: float | None = None) -> str | None:
        """live-status 응답을 live_info에 적고 상태를 돌려준다. 내용이 없으면 None(live_info는 그대로)."""
        info = chzzk.parse_live_info(resp)
        if not info:
            return None
        self.live_info[cid] = {**self.live_info.get(cid, {}), **info, "at": now or time.time()}
        return info.get("status")

    async def follow_show_loop(self) -> None:
        """표시용 확인 루프. FOLLOW_SHOW_TICK마다, 또는 note_view가 깨우면 곧바로 한 회차를 시도한다.
        refresh_follow_show는 이 태스크 하나만 부르므로 회차가 겹치지 않는다. 회차 중에 온 깨우기는 남아 있다가
        끝난 뒤 한 번 더 시도하게 하지만, 5분 상한에 걸려 요청은 나가지 않는다."""
        while True:
            self.show_wake.clear()
            try:
                await self.refresh_follow_show()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("팔로우 방송 확인 오류", extra={"event": "follow_show_error"})
            try:
                await asyncio.wait_for(self.show_wake.wait(), timeout=FOLLOW_SHOW_TICK)
            except asyncio.TimeoutError:
                pass

    async def refresh_follow_show(self) -> int:
        """설정 탭 팔로우 목록 표시용. 설정 탭이 열려 있고(보이는 탭이 FOLLOW_VIEW_SEC 안에 목록을 읽음) Chrome이 꺼진 동안
        (대기·멈춤·로그인 필요 등, 3순위와 상관없이) 앞 FOLLOW_MAX개 팔로우의 방송 상태를 FOLLOW_PUBLIC_SEC마다
        공개 API로 보고 live_info에만 적는다. 아무도 보지 않으면 부르지 않는다.
        self.live에는 넣지 않아 시청 판단은 바꾸지 않는다. 시청 중에는 탭 안 방송 목록(refresh_followings)이 맡는다.
        PoC 중에는 쉬고, 최근에 본 채널(그룹·고정·3순위 확인)은 건너뛴다. 연달아 전송 실패(public_down)면
        이번 회차를 그만둔다. 404·내용 없는 채널은 실패로 세지 않고 다음 채널로 넘어간다. 상태를 읽은 채널 수를 돌려준다."""
        now = time.time()
        if self.tab is not None or not self.follow_ids or now - self.follow_show_at < FOLLOW_PUBLIC_SEC:
            return 0
        if self.view_at is None or time.monotonic() - self.view_at > FOLLOW_VIEW_SEC:  # 설정 탭이 열려 있지 않다(또는 숨은 탭)
            return 0
        if self.poc_pause or poc_running(self.data):
            return 0
        self.follow_show_at = now
        seen = fails = 0
        for cid in list(self.follow_ids):
            if self.tab is not None:  # 그사이 Chrome을 띄웠다
                return seen
            if time.time() - (self.live_info.get(cid) or {}).get("at", 0) < FOLLOW_PUBLIC_SEC:
                continue
            if self._apply_live_hint(cid) is not None:
                seen += 1
                continue
            resp = await asyncio.to_thread(public_get, chzzk.live_status_url(cid))
            if self.note_live(cid, resp) is not None:
                seen += 1
            if public_down(resp):
                fails += 1
                if fails >= FOLLOW_SHOW_FAILS:
                    log.warning("팔로우 방송 확인이 연달아 실패해 이번 회차를 그만둠",
                                extra={"event": "follow_show_failed", "fields": {"checked": seen}})
                    return seen
            else:
                fails = 0
            await asyncio.sleep(0.2)
        self.follow_show_done = time.time()
        return seen

    def _load_follow_cache(self) -> None:
        """앞서 받은 팔로잉 목록(state/followings.json). 손으로 고쳤거나 다른 판이 쓴 꼴이라 읽지 못하면 '모름'으로
        둔다(시작을 막지 않는다). 항목이 있었는데 하나도 쓸 수 없으면 '팔로우 0개'가 아니라 '모름'이다."""
        try:
            d = json.loads((self.state_dir / "followings.json").read_text())
            raw = d["list"]
            if raw and not clean_followings(raw):
                raise ValueError("쓸 수 있는 항목이 없음")
            self.set_followings(raw, d.get("at"))
            self.follow_at = 0.0  # 다음 시청 때 새로 받는다
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001 - 캐시는 없어도 된다
            log.warning("팔로잉 캐시를 읽지 못해 무시함", extra={"event": "follow_cache_bad",
                                                                "fields": {"error": type(e).__name__}})

    def set_followings(self, lst: list[dict], at: str | None) -> None:
        """팔로잉 목록을 바꾼다. 치지직 응답과 캐시 파일이 모두 이곳을 지난다. 채널 ID가 32자리 16진수가 아닌 항목은
        버린다(주소 경로·고정 요청에 그대로 들어가므로). 먼저 모두 검사하고 끝난 뒤에 한꺼번에 바꾼다."""
        lst = clean_followings(lst)
        self.follow_list = lst
        self.follow_list_at = at
        self.follow_all = {x["id"] for x in lst}
        self.follow_known = True
        self.follow_ids = [x["id"] for x in lst][:FOLLOW_MAX]
        self.follow_names = {x["id"]: x["name"] for x in lst}

    async def refresh_followings(self, force: bool = False) -> None:
        """팔로잉 목록은 3순위가 꺼져 있어도 1시간마다 받는다(일일 요약 범위, 설정 탭 팔로우 목록).
        방송 중 팔로잉도 3순위와 상관없이 5분마다 받는다(탭 안 요청 하나. 설정 탭의 방송 중·시청자 표시).
        Chrome이 꺼져 있으면 아무것도 하지 않는다. 그동안 표시용 방송 상태는 설정 탭을 보는 동안에만
        refresh_follow_show가 공개 API로 본다."""
        if self.tab is None:
            return
        now = time.time()
        if force or now - self.follow_at >= FOLLOW_REFRESH_SEC:
            lst = chzzk.parse_followings(await self.fetch(chzzk.FOLLOWINGS))
            if lst is not None:
                self.follow_at = now
                keep = [{"id": x["id"], "name": x["name"], "open": x["open"]} for x in lst]
                at = now_iso()
                self.set_followings(keep, at)
                (self.state_dir / "followings.json").write_text(json.dumps({"at": at, "list": keep},
                                                                           ensure_ascii=False))
                log.info(f"팔로잉 {len(lst)}개", extra={"event": "followings"})
        if force or now - self.follow_live_at >= FOLLOW_LIVE_SEC:
            lst = chzzk.parse_followings(await self.fetch(chzzk.FOLLOWINGS_LIVE))
            if lst is not None:
                self.follow_live = {x["id"] for x in lst}
                self.follow_live_at = now
                self.note_follow_live(lst, now)

    def note_follow_live(self, lst: list[dict], now: float) -> None:
        """방송 중 팔로잉 응답을 채널 정보(live_info)에 옮긴다. 목록에 없는 팔로우 채널은 방송 중이 아니다."""
        live_ids = set()
        for x in lst:
            live_ids.add(x["id"])
            upd = {"status": "OPEN", "viewers": x.get("viewers"), "title": x.get("title"), "at": now}
            if x.get("name"):
                upd["name"] = x["name"]
            self.live_info[x["id"]] = {**self.live_info.get(x["id"], {}), **upd}
        for cid in self.follow_all - live_ids:
            self.live_info[cid] = {**self.live_info.get(cid, {}), "status": "CLOSE", "viewers": 0, "at": now}

    # ---- Chrome ----

    async def launch(self, values: dict) -> None:
        self.version = self.version or await asyncio.to_thread(browser.chrome_version)
        headless = self.cfg.mode == "headless"
        env = browser.child_env(display=not headless)  # 쿠키 환경 변수는 Chrome에 넘기지 않는다
        profile = self.data / "profile"
        profile.mkdir(parents=True, exist_ok=True)
        if browser.chrome_running() and not poc_running(self.data):
            n = kill_chrome()  # 앞 프로세스가 남긴 Chrome(웹 프로세스가 죽었다 다시 뜬 경우)
            log.warning(f"남은 Chrome {n}개를 끔", extra={"event": "stale_chrome"})
            await asyncio.sleep(2)
        stale = browser.clear_stale_locks(profile)
        if stale:
            log.info("남은 프로필 잠금을 지움", extra={"event": "stale_lock", "fields": {"files": stale}})
        sandbox = browser.sandbox_requested()
        self.sandbox = {"requested": sandbox, "active": None, "detail": "확인 전"}
        tab = Tab(profile, self.data / "logs", on_dead=self._mark_dead)
        self.chrome_busy += 1
        try:
            await tab.start(launch_args(headless, self.version), env, sandbox=sandbox)
            seen = browser.version_number(tab.browser_version) or self.version
            if seen != self.chrome_seen:  # 처음 띄울 때(판이 바뀌었을 때) 한 번
                self.chrome_seen = seen
                log.info(f"Chrome {seen or '판 모름'}", extra={"event": "chrome_version", "fields": {"version": seen}})
            await tab.set_cookies(cookie_list(values))
            if self.cfg.quality == "144p-rewrite":
                await tab.pin_master(144, "rewrite")
        except browser.SandboxError:
            self.sandbox.update(active=False, detail=browser.SANDBOX_HINT)
            try:
                await tab.close()
            finally:
                self.chrome_busy = max(0, self.chrome_busy - 1)
            raise
        except Exception:
            self.sandbox.update(detail="Chrome 기동 중 오류로 확인하지 못함")  # active는 None(모름) 그대로
            try:
                await tab.close()
            finally:
                self.chrome_busy = max(0, self.chrome_busy - 1)
            raise
        except BaseException:  # 취소 등: 원본처럼 닫지 않고 넘기되 수명 표시는 되돌린다
            self.chrome_busy = max(0, self.chrome_busy - 1)
            raise
        self.tab = tab
        await self.check_sandbox(final=False)
        if self.sandbox["active"] is None:
            # 원격 페이지(로그인한 치지직, 제3자 광고)를 열기 전에 판정한다. 빈 페이지를 다시 열어 renderer를 만들고
            # 더 기다린다. 그래도 모르면 SandboxUnknown으로 멈춘다(판정 없이 원격 페이지를 열지 않는다)
            try:
                await tab.navigate("about:blank")
            except Exception:
                pass
            await self.check_sandbox(final=True, tries=SANDBOX_BLANK_TRIES)

    async def check_sandbox(self, final: bool = True, tries: int = 5, proc: Path = Path("/proc")) -> dict:
        """띄운 Chrome의 renderer로 샌드박스가 걸렸는지 보고 상태(sandbox)에 적는다. 판정이 나오면 한 번 남긴다.
        renderer가 아직 없으면 1초 간격으로 tries번까지 본다. final=False면 그래도 없을 때 남기지 않고
        첫 페이지를 연 뒤(open_watch) 다시 본다. 요청했는데 걸리지 않았으면 SandboxInactive, 끝까지 판정하지
        못했으면(모름) SandboxUnknown으로 멈춘다(run이 Chrome을 닫고 쉬었다 다시 함). 끄고 띄웠으면 경고만."""
        pid = getattr(getattr(self.tab, "proc", None), "pid", None)
        r = {"active": None, "renderers": 0, "detail": "Chrome 프로세스 번호를 모름"}
        for i in range(tries if pid is not None else 0):
            try:
                r = await asyncio.to_thread(browser.sandbox_state, pid, proc)
            except Exception as e:  # 점검이 실패해도 시청은 멈추지 않는다
                r = {"active": None, "renderers": 0, "detail": f"점검 오류 {type(e).__name__}"}
            if r["active"] is not None or i == tries - 1:
                break
            await asyncio.sleep(1)
        req = self.sandbox["requested"]
        if r["active"] is None and not final:
            self.sandbox = {"requested": req, "active": None, "detail": r["detail"] + "(페이지를 연 뒤 다시 봄)"}
            return self.sandbox
        if not req:
            detail = f"CHROME_SANDBOX=0으로 끔. {r['detail']}"
        elif r["active"] is False:
            detail = f"켜고 띄웠지만 걸리지 않음: {r['detail']}"
        else:
            detail = r["detail"]
        self.sandbox = {"requested": req, "active": r["active"], "detail": detail}
        fields = {"requested": req, "active": r["active"], "renderers": r["renderers"]}
        if not req:
            log.warning("Chrome 샌드박스를 끈 채 띄움(CHROME_SANDBOX=0). renderer가 뚫리면 쿠키·프로필에 바로 닿습니다",
                        extra={"event": "sandbox_off", "fields": fields})
        elif r["active"]:
            log.info(f"Chrome 샌드박스 켜짐: {detail}", extra={"event": "sandbox", "fields": fields})
        else:
            log.warning(f"Chrome 샌드박스 확인 실패: {detail}", extra={"event": "sandbox_inactive", "fields": fields})
            if r["active"] is False:  # 켜라고 했는데 renderer가 밖에 있다: 이 Chrome으로 계속 보지 않는다
                raise browser.SandboxInactive(r["detail"])
            raise browser.SandboxUnknown(r["detail"])  # 여러 번 봐도 모름: 걸렸다고 확인하지 못한 채 보지 않는다
        return self.sandbox

    def _mark_dead(self, why: str) -> None:
        log.warning("Chrome이 닫히거나 탭이 죽음", extra={"event": "crash_detected", "fields": {"why": why}})
        self.wake.set()

    async def close_browser(self, reason: str, keep_session: bool = False) -> None:
        if self.capture_task and not self.capture_task.done():
            self.capture_task.cancel()
        tab = self.tab
        if tab is not None and tab.alive() and reason not in ("restart", "error"):
            try:
                await asyncio.wait_for(self.snapshot_balances(force=True), 15)
            except Exception:
                pass
        if not keep_session:
            self.note_unclaimed(reason)
            self.reset_channel_state()
        if self.session_id is not None and not keep_session:
            self.store.close_session(self.session_id, reason)
            self.session_id = None
            self.session_started = None
            self.session_wall = None
            self.hour_anchor = None
            self.last_amount = None
        self.tab = None
        if tab is not None:
            try:
                await asyncio.wait_for(tab.close(), timeout=40)
            except Exception:
                pass
            finally:
                self.chrome_busy = max(0, self.chrome_busy - 1)
        self.info["video"] = {}
        self.info["ad"] = False

    async def open_watch(self, values: dict, cid: str) -> None:
        self.set_state("STARTING", "Chrome을 띄우는 중")
        if self.session_id is not None and self.cur != cid:  # Chrome을 다시 띄우는 사이 볼 채널이 바뀌었다
            self.end_session("switch")
        self.cur = cid
        await self.launch(values)
        await self.load_page()
        if self.sandbox["active"] is None:  # Chrome을 띄운 직후에는 renderer가 없었다
            await self.check_sandbox()
        login = chzzk.parse_logged_in(await self.fetch(chzzk.USER_STATUS))
        self.info["login"] = {"ok": bool(login.get("logged_in")), "at": now_iso()}
        if not login.get("logged_in"):
            self.store.add_event("login_required", cid, **login)
            self.set_state("LOGIN_REQUIRED", "로그인이 안 됩니다(쿠키 만료 또는 잘못된 쿠키)")
            raise Leave("login")
        await self.refresh_followings(force=True)
        await self.begin_channel()

    def note_unclaimed(self, reason: str) -> None:
        """보인 1시간 보상을 받지 못한 채 채널을 떠나면 남긴다(보상을 잃었을 수 있다)."""
        c = self.prev_hour_claim
        if c and (c.get("claimId") or "?") not in self.hour_recorded:
            self.store.add_event("hour_left_unclaimed", self.cur, reason=reason, claim_amount=c.get("amount"),
                                 clicked=(c.get("claimId") or "?") in self.clicked_claims)
            log.warning("1시간 보상을 받지 못한 채 떠남", extra={"event": "hour_left_unclaimed", "fields": {"reason": reason}})

    def reset_channel_state(self) -> None:
        """채널을 바꾸거나 시청을 그만둘 때 채널에 묶인 판단을 버린다."""
        self.sim_no_accrual_until = 0.0
        self.accrual.reset()
        self.acc_tick_at = None
        self.acc_baseline = None
        self.prev_hour_claim = None
        self.hour_seen_at = None
        self.clicked_claims = {}
        self.hour_recorded = set()
        self.hour_amount_pending = None
        self.hour_pending_polls = 0
        self.inherited_claims = set()
        self.hour_not_here = set()
        self.hour_first_seen = {}
        self.power_active = None
        self.info.pop("accrual_clues", None)

    def end_session(self, reason: str) -> None:
        self.note_unclaimed(reason)
        self.reset_channel_state()
        if self.session_id is not None:
            self.store.close_session(self.session_id, reason)
        self.session_id = None
        self.session_started = None
        self.session_wall = None
        self.hour_anchor = None
        self.last_amount = None
        self.hour_fail = 0
        self.claim_tries = {}

    async def switch_to(self, cid: str, reason: str) -> None:
        """같은 Chrome에서 다른 채널로 옮긴다. 1시간 카운터가 이어지는지는 기록만 한다(미확인)."""
        old = self.cur
        lp_old = chzzk.parse_log_power(await self.fetch(chzzk.log_power_url(old))) if old else None
        self.switches += 1
        self.store.add_event("switch", cid, frm=old, reason=reason,
                             old_claims=[c.get("claimType") for c in (lp_old or {}).get("claims", [])],
                             hour_anchor=self.hour_anchor)
        log.info(f"채널 전환 {self.ch_label(old)} → {self.ch_label(cid)} ({reason})", extra={"event": "switch"})
        if old:  # 옮기기 전 채널에서 쌓인 몫을 마저 적는다
            if lp_old and lp_old["amount"] is not None and self.last_amount is not None:
                self.note_amount(old, lp_old["amount"], "watch")
        self.end_session("switch")
        self.cur = cid
        self.pending_better = None
        self.info["live"] = self.live_info.get(cid, {})
        self.info["channel"] = {}
        mem = container_memory_mb()
        if mem is not None and mem >= MEM_SOFT_MB:
            self.store.add_event("maintenance", cid, reason="switch", mem_before=mem)
            self.maintenance_pending = True
            raise Restart("채널을 옮기며 메모리 정리", planned=True)
        self.set_state("STARTING", f"{self.ch_label(cid)}(으)로 옮기는 중")
        await self.load_page()
        await self.begin_channel()

    async def begin_channel(self) -> None:
        cid = self.cur
        await self.load_channel_info(cid)
        await self.refresh_tier()
        lp = chzzk.parse_log_power(await self.fetch(chzzk.log_power_url(cid)))
        if lp and not lp.get("active"):
            self.store.add_event("inactive", cid)
            self.set_state("IDLE", f"{self.ch_label(cid)}: 통나무 파워가 꺼져 있어 건너뜁니다")
            raise Leave("inactive")
        if lp and lp["amount"] is not None:
            if self.last_amount is None:
                self.last_amount = lp["amount"]
                self.info["balance"] = lp["amount"]
            elif self.prev_hour_claim is None:  # Chrome 재시작 사이에 쌓인 몫
                self.note_amount(cid, lp["amount"], "watch")
            # 1시간 보상이 걸린 채 다시 띄웠으면 그 사이 차액은 첫 poll_power가 보상과 함께 판단한다
        if self.session_id is None:
            self.session_id = self.store.open_session(cid)
            self.session_started = time.monotonic()
            self.session_wall = time.time()
            self.hour_anchor = now_iso()
            self.inherited_claims = {c.get("claimId") or "?" for c in (lp or {}).get("claims", [])
                                     if c.get("claimType") == chzzk.WATCH_1_HOUR}
            self.store.add_event("session_start", cid, balance_after=self.last_amount, mode=self.cfg.mode,
                                 quality=self.cfg.quality, claims=[c.get("claimType") for c in (lp or {}).get("claims", [])])
        self.set_state("RECOVERING" if self.recover["level"] else "WATCHING", "재생 확인 중" if self.recover["level"] else "")
        if self.maintenance_pending:
            self.maintenance_pending = False
            after = container_memory_mb()
            log.info(f"Chrome을 다시 띄운 뒤 메모리 {after} MB", extra={"event": "maintenance_done"})
            self.store.add_event("maintenance_done", cid, mem_after=after)
        await self.snapshot_balances()
        await self.screenshot()

    async def load_channel_info(self, cid: str) -> None:
        ch = chzzk.parse_channel(await asyncio.to_thread(public_get, chzzk.channel_url(cid)))
        if ch:
            self.info["channel"] = ch
            self.live_info.setdefault(cid, {})["name"] = ch.get("name")
            if ch.get("name"):
                self.save_channel_name(cid, ch["name"])

    async def load_page(self, reload: bool = False) -> None:
        tab = self.tab
        if reload:
            await tab.reload()
        else:
            await tab.navigate(chzzk.live_url(self.cur))
        await tab.wait_selector("video", 45)
        await asyncio.sleep(3)
        await self.wait_ad()
        await self.apply_audio()
        self.quality_tries = 0
        await self.apply_quality()
        self.last_t = None
        self.accrual.rebase()       # 같은 채널의 새로고침·재시작: 적격 시간만 다시(회차·래치·보류 시계는 그대로)
        self.acc_tick_at = None

    async def fetch(self, url: str, method: str = "GET") -> dict:
        try:
            if method == "GET":
                return await self.tab.evaluate(chzzk.FETCH_JSON, url)
            return await self.tab.evaluate(chzzk.FETCH_METHOD, {"url": url, "method": method})
        except Exception as e:
            return {"error": type(e).__name__}

    async def video_state(self) -> dict:
        try:
            return await self.tab.evaluate(chzzk.VIDEO_STATE)
        except Exception as e:
            return {"error": type(e).__name__}

    async def ad_state(self) -> dict:
        try:
            return await self.tab.evaluate(chzzk.AD_STATE) or {}
        except Exception:
            return {}

    async def apply_audio(self) -> None:
        try:
            await self.tab.evaluate(chzzk.APPLY_AUDIO, self.cfg.volume)
        except Exception:
            pass

    async def wait_ad(self, limit: float = 300) -> dict:
        """광고가 끝날 때까지 기다린다. SKIP은 누르지 않는다."""
        res = {"seen": False, "skip_shown": False}
        t0 = time.monotonic()
        while time.monotonic() - t0 < limit:
            if not self.tab.alive():
                break
            ad = await self.ad_state()
            vs = await self.video_state()
            if ad.get("ad"):
                if not res["seen"]:
                    self.info["ad"] = True
                    self.detail = "광고가 끝나길 기다리는 중(SKIP 누르지 않음)"
                res["seen"] = True
                res["skip_shown"] = res["skip_shown"] or bool(ad.get("skip"))
            if vs.get("video") and (vs.get("t") or 0) > 1 and not vs.get("paused") and not ad.get("ad"):
                break
            await asyncio.sleep(3)
        res["waited"] = round(time.monotonic() - t0, 1)
        self.info["ad"] = False
        if res["seen"]:
            self.store.add_event("ad", self.cur, **res)
        return res

    async def apply_quality(self) -> None:
        if self.cfg.quality == "144p-rewrite":
            self.info["quality"] = {"mode": "144p-rewrite", "pin": dict(self.tab.pin_stats)}
            return
        self.quality_tries += 1
        res: dict = {"mode": "lowest", "ok": False, "try": self.quality_tries}
        step = "attach"
        try:
            async with self.tab.playwright() as page:
                step = "hover"
                box = await page.locator("video").first.bounding_box()
                if box:
                    await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    await asyncio.sleep(0.5)
                    await page.mouse.move(box["x"] + box["width"] / 2 + 10, box["y"] + box["height"] / 2 + 10)
                try:
                    step = "setting_button"
                    await page.locator(chzzk.SETTING_BUTTON).first.click(timeout=8000)
                    step = "quality_entry"
                    await page.locator(chzzk.QUALITY_ENTRY).first.click(timeout=5000)
                    step = "quality_items"
                    await page.locator(chzzk.QUALITY_ITEM).first.wait_for(timeout=5000)
                    items = await page.evaluate(chzzk.QUALITY_ITEMS)
                    low = chzzk.lowest_item(items)
                    if low:
                        if not low["checked"]:
                            await page.locator(chzzk.QUALITY_ITEM).nth(low["idx"]).click(timeout=5000)
                        res.update(ok=True, picked=low["text"], height=low["height"])
                finally:
                    await page.keyboard.press("Escape")
                    await page.mouse.move(5, 5)
        except Exception as e:
            res["error"] = f"{type(e).__name__} at {step}"
        self.info["quality"] = res
        if res["ok"]:
            log.info(f"화질 {res.get('picked')}", extra={"event": "quality", "fields": res})
        else:
            log.warning("화질 메뉴를 고르지 못함", extra={"event": "quality_failed", "fields": res})

    async def refresh_tier(self) -> None:
        tier = chzzk.parse_tier(await self.fetch(chzzk.subscription_url(self.cur)))
        self.info["tier"] = tier.get("tier")
        self.info["multiplier"] = chzzk.multiplier(tier.get("tier"))
        self.info["tier_at"] = time.monotonic()

    async def screenshot(self) -> None:
        try:
            await self.tab.screenshot(self.state_dir / "live.png")
            self.info["shot_at"] = now_iso()
        except Exception:
            pass

    async def snapshot_balances(self, force: bool = False) -> bool:
        """전체 채널 보유량(balances API)을 남긴다. 일일 요약에서 기록과 대조한다."""
        now = time.time()
        if not force and now - self.balances_at < BALANCES_SEC:
            return False
        bal = chzzk.parse_balances(await self.fetch(chzzk.BALANCES))
        if bal is None:
            return False
        self.balances_at = now
        self.balances_last = bal
        amounts = {cid: v["amount"] for cid, v in bal.items()}
        self.store.add_balances(amounts)
        scope = self.report_scope()
        self.info["balances"] = {"at": now_iso(), "total": sum(amounts.values()), "channels": len(amounts),
                                 "scoped_total": sum(v for c, v in amounts.items() if c in scope),
                                 "scoped_channels": sum(1 for c, v in amounts.items() if c in scope and v)}
        for cid, v in bal.items():
            if v.get("active") is False and cid in [c["id"] for c in self.cfg.channels]:
                self.inactive_until[cid] = now + INACTIVE_TTL
        return True

    # ---- 시청 루프 ----

    async def watch_loop(self) -> None:
        cid = self.cur
        last_login = last_shot = time.monotonic()
        last_metrics = 0.0
        last_poll = time.monotonic()
        while True:
            if not self.tab.alive():
                raise Restart("Chrome이 닫힘")
            if self.cfg_changed:
                await self.claim_pending(cid)
                raise Leave("config")
            why = self.stop_reason()
            if why:
                await self.claim_pending(cid)
                raise Leave(why)
            if self.cookies_changed:
                self.cookies_changed = False
                if cookies.load(self.data) is None:
                    self.store.add_event("login_required", cid, reason="cookie_deleted")
                    self.set_state("LOGIN_REQUIRED", "저장된 쿠키가 지워졌습니다")
                    raise Leave("no_cookie")
                self.store.add_event("manual", cid, action="new_cookie")
                raise Restart("새 쿠키 적용", planned=True)
            await self.handle_commands()
            if not self.tab.alive():
                raise Restart("Chrome이 닫힘")

            vs = await self.video_state()
            ad = await self.ad_state()
            now = time.monotonic()
            try:
                media = await self.tab.evaluate(chzzk.MEDIA_BYTES) or {}
            except Exception:
                media = {}
            span = max(1.0, now - last_poll)
            last_poll = now
            self.info["media_kbps"] = round(media["kb"] * 8 / span) if media.get("sized") else None
            self.info["media_tracks"] = media.get("tracks")
            self.info["media_segments"] = media.get("n")
            self.info["video"] = {k: vs.get(k) for k in ("t", "paused", "muted", "volume", "h", "ready", "error")}
            self.info["last_poll"] = now_iso()
            if "error" in vs and not self.tab.alive():
                raise Restart("탭이 닫힘")

            ad_seen = bool(ad.get("ad"))
            if ad_seen:
                await self.wait_ad()
                self.last_t = None
                vs = await self.video_state()
            t = vs.get("t")
            playing = bool(vs.get("video") and not vs.get("paused") and t is not None)
            if playing and (self.last_t is None or t < self.last_t - 1):
                verdict = "baseline"  # 처음 보거나 페이지를 다시 불러 currentTime이 처음부터: 다음 확인에서 판단
            elif playing and t > self.last_t + 1:
                verdict = "ok"
            else:
                verdict = "stall"
            if verdict == "ok":
                if self.recover["level"]:
                    took = round(time.monotonic() - self.recover["since"], 1)
                    self.recover.update(level=0, since=None, last={"at": now_iso(), "took_sec": took,
                                                                   "steps": self.recover.get("steps", [])})
                    self.store.add_event("recover", cid, took_sec=took, steps=self.recover["last"]["steps"])
                    log.info(f"재생 복구됨 ({took}초)", extra={"event": "recovered", "fields": {"took_sec": took}})
                self.set_state("WATCHING", "")
                q = self.info.get("quality") or {}
                if (self.cfg.quality == "lowest" and vs.get("h") and self.quality_tries < QUALITY_TRIES
                        and (not q.get("ok") or vs["h"] > (q.get("height") or 0))):
                    await self.apply_quality()  # 고르지 못했거나 플레이어가 화질을 올렸으면 다시 고른다
            # 기준점은 복구 단계보다 먼저 옮긴다(새로고침하면 load_page가 None으로 되돌린다)
            self.last_t = t if vs.get("video") else None
            if verdict == "stall":
                await self.recover_step(vs)

            await self.apply_audio()
            poll_ok, gained = await self.poll_power(cid)
            mono = time.monotonic()
            dt = 0.0 if self.acc_tick_at is None else mono - self.acc_tick_at
            self.acc_tick_at = mono
            eligible = (verdict == "ok" and not ad_seen and not vs.get("muted") and self.state == "WATCHING"
                        and not self.recover["level"])
            await self.on_accrual(cid, self.accrual.tick(mono, dt, eligible, poll_ok, gained))
            if self.accrual.should_notify(mono):
                self.notify_stall(cid)

            if time.time() - self.live_at >= SCHED_SEC or self.just_claimed:
                await self.decide(claimed=self.just_claimed)
            if self.just_claimed:
                self.just_claimed = False
                await self.check_memory(cid, after_claim=True)  # 다음 보상까지 가장 여유 있을 때 정리
            if now - last_login >= LOGIN_CHECK_SEC:
                last_login = now
                login = chzzk.parse_logged_in(await self.fetch(chzzk.USER_STATUS))
                if login.get("ok"):
                    self.info["login"] = {"ok": bool(login.get("logged_in")), "at": now_iso()}
                    if not login.get("logged_in"):
                        self.store.add_event("login_required", cid)
                        self.set_state("LOGIN_REQUIRED", "로그인이 풀렸습니다. 새 쿠키를 올리세요")
                        raise Leave("login")
            if time.monotonic() - self.info.get("tier_at", 0) >= TIER_CHECK_SEC:
                await self.refresh_tier()
            late = datetime.now(KST)
            await self.snapshot_balances(force=late.hour == 23 and late.minute >= 55 and time.time() - self.balances_at > 300)
            if now - last_metrics >= METRICS_SEC:
                last_metrics = now
                await self.check_memory(cid)
            if now - last_shot >= SHOT_SEC:
                last_shot = now
                await self.screenshot()

            wait = RECOVER_POLL if self.recover["level"] else self.cfg.poll_sec + random.uniform(-5, 5)
            # 시청 중에는 다음 바퀴가 요청을 본다(고정·설정은 live_at=0·cfg_changed로, 멈춤은 설정 파일로).
            # 바퀴 사이에 온 요청으로 바로 다시 돌면 재생 시각이 덜 늘어 멈춤으로 잘못 판단하므로 따라잡지 않는다
            await self.sleep(wait, catch_up=False)

    async def decide(self, claimed: bool = False, during: str | None = None) -> None:
        """시청 중 판단: 시간대 밖이면 그만, 볼 채널이 바뀌면 Switch, 볼 방송이 없으면 Leave."""
        cid = self.cur
        if not scheduler.in_active_hours(datetime.now(KST), self.cfg.active_hours):
            await self.claim_pending(cid)
            self.set_state("IDLE", f"활성 시간대({self.cfg.active_hours}) 밖")
            raise Leave("hours")
        await self.refresh_followings()
        known = {c: self.live[c] for c in (cid,) if during and c in self.live}
        await self.check_live(self.order(), watching=True)
        self.live.update(known)  # 멈춤 경로에서 방금 확인한 종료를 덮어쓰지 않는다
        dec = scheduler.choose(self.order(), self.live, cid, self.cfg.preempt, self.pin_target(), claimed=claimed,
                               pin_switch=self.cfg.pin_switch)
        self.pending_better = dec.better if dec.reason == "pending" else None
        if dec.target != cid and not (dec.reason == "pinned" and self.cfg.pin_switch == "instant"):
            await self.claim_pending(cid)  # 보류 시험 중이어도 떠나기 전에 보인 1시간 보상은 받는다(고정 instant는 누르지 않음)
        if dec.reason == "removed" and self.skipped_inactive(cid):
            # 잔액 조회(snapshot_balances)가 통나무 꺼짐을 알려 건너뛰는 채널. 사용자가 목록에서 뺀 것이 아니므로
            # 페이지에서 꺼짐을 본 경우(begin_channel)와 같은 'inactive'로 남긴다
            self.store.add_event("inactive", cid, source="balances", status=self.live.get(cid), during=during)
            if dec.target is None:
                self.set_state("IDLE", f"{self.ch_label(cid)}: 통나무 파워가 꺼져(잔액 기준) 건너뜁니다")
                raise Leave("inactive")
            self.just_claimed = False
            raise Switch(dec.target, "inactive")
        if dec.target is None and dec.reason == "removed":
            # 보던 채널이 목록 밖으로 빠졌고(고정 풀기·그룹에서 뺌·3순위 끔·통나무 꺼짐) 볼 다른 방송은 없다.
            # 방송은 계속될 수 있으니 '방송 종료'(offline)로 남기지 않는다.
            self.store.add_event("removed", cid, status=self.live.get(cid), during=during)
            self.set_state("IDLE", "보던 채널이 수집 목록에서 빠짐")
            raise Leave("removed")
        if dec.target is None:
            sim = self.sim_offline.get(cid, 0) > time.time()
            self.store.add_event("offline", cid, status=self.live.get(cid), simulated=sim, during=during)
            self.set_state("IDLE", "방송이 끝남" + (" (시험)" if sim else ""))
            raise Leave("offline")
        if dec.target != cid:
            self.just_claimed = False
            if dec.reason == "ended":
                self.store.add_event("offline", cid, status=self.live.get(cid),
                                     simulated=self.sim_offline.get(cid, 0) > time.time(), during=during)
            raise Switch(dec.target, dec.reason)

    async def check_memory(self, cid: str, after_claim: bool = False) -> None:
        try:
            m = await self.tab.evaluate(chzzk.PAGE_METRICS) or {}
        except Exception:
            m = {}
        mem = container_memory_mb()
        m["mem_mb"] = mem
        m["at"] = now_iso()
        m["attaches"] = self.tab.attaches
        self.info["page"] = m
        log.info("메모리", extra={"event": "metrics", "fields": m})
        if mem is None:
            return
        why = None
        if mem >= MEM_HARD_MB:
            why = "hard"
        elif mem >= MEM_SOFT_MB and after_claim:
            why = "soft_after_claim"
        if why:
            self.store.add_event("maintenance", cid, reason=why, mem_before=mem, metrics=m)
            log.warning(f"메모리 {mem} MB, Chrome 다시 띄움({why})", extra={"event": "maintenance_restart"})
            self.maintenance_pending = True
            raise Restart("메모리 정리", planned=True)

    async def recover_step(self, vs: dict) -> None:
        r = self.recover
        if r["level"] == 0:
            r.update(since=time.monotonic(), count=r["count"] + 1, steps=[])
            log.warning("재생이 멈춤", extra={"event": "stall", "fields": {"video": self.info["video"]}})
        r["level"] += 1
        if r["level"] > 5:  # play·새로고침·Chrome 재시작 3번으로도 안 되면 오류로 쉬었다가 처음부터
            raise RuntimeError("재생 복구 실패")
        step = {1: "play", 2: "reload"}.get(r["level"], "restart")
        if step != "play":  # 방송이 끝나 멈춘 것이면 복구하지 않고 다음 판단으로 간다
            info = chzzk.parse_live_info(await asyncio.to_thread(public_get, chzzk.live_status_url(self.cur)))
            if info and info.get("status") != "OPEN":
                self.live[self.cur] = info.get("status")
                self.live_info[self.cur] = {**self.live_info.get(self.cur, {}), **info}
                r.update(level=0, since=None)
                await self.decide(during="recover")  # 다음 채널이 방송 중이면 같은 Chrome에서 옮긴다
        r["steps"].append({"at": now_iso(), "step": step})
        self.set_state("RECOVERING", {"play": "재생 다시 시작", "reload": "새로고침", "restart": "Chrome 재시작"}[step])
        if step == "play":
            await self.apply_audio()  # muted 해제와 play()
        elif step == "reload":
            try:
                await self.load_page(reload=True)
            except Exception as e:
                log.warning(f"새로고침 실패 {type(e).__name__}", extra={"event": "reload_failed"})
        else:
            raise Restart("재생 복구(새로고침으로 안 됨)")

    async def poll_power(self, cid: str) -> tuple[bool, bool]:
        """(조회 성공, 5분 적립이 보였는가). 1시간 보상은 claimId로 따라간다."""
        lp = chzzk.parse_log_power(await self.fetch(chzzk.log_power_url(cid)))
        if not lp or lp["amount"] is None:
            return False, False
        if time.time() < self.sim_no_accrual_until and self.last_amount is not None and not lp["claims"]:
            lp = {**lp, "amount": self.last_amount}  # 시험: 금액 변화를 감춘다(끝나면 감춘 몫이 한 번에 보인다)
        if lp.get("active") is not None and lp.get("active") != self.power_active:
            if self.power_active is not None:
                self.store.add_event("power_active", cid, active=lp.get("active"))
                log.warning(f"통나무 파워 켜짐 바뀜 → {lp.get('active')}", extra={"event": "power_active"})
            self.power_active = lp.get("active")
        hour = next((c for c in lp["claims"] if c.get("claimType") == chzzk.WATCH_1_HOUR), None)
        prev = self.prev_hour_claim
        gained = False
        if self.hour_amount_pending:
            gained = self.settle_pending_hour(cid, lp["amount"])
        elif prev and (hour is None or hour.get("claimId") != prev.get("claimId")):
            gained = self.hour_gone(cid, prev, lp["amount"], "poll")
        else:
            gained = self.note_amount(cid, lp["amount"], "watch") > 0
        if hour is not None:
            mono = time.monotonic()
            hid = hour.get("claimId") or "?"
            if hid not in self.hour_first_seen:  # 세션 시작 때 이미 있던 보상은 언제 생겼는지 모른다
                self.hour_first_seen[hid] = None if hid in self.inherited_claims else time.time()
            if prev is None or prev.get("claimId") != hour.get("claimId"):
                self.hour_seen_at = mono
                self.store.add_event("hour_seen", cid, claim_amount=hour.get("amount"),
                                     minutes_since_anchor=self._since_anchor())
            self.prev_hour_claim = hour
            due = mono - (self.hour_seen_at or mono) >= self.cfg.hold_hour_claim_min * 60
            recent = mono - self.clicked_claims.get(hid, -1e9) < 60  # 방금 누른 것은 목록 반영을 기다린다
            if due and not recent:
                await self.claim_hour(cid, hour)
        for claim in lp["claims"]:
            if claim.get("claimType") != chzzk.WATCH_1_HOUR and self.cfg.claim_others and claim.get("claimId"):
                await self.claim_other(cid, claim)
        if hour is None:
            self.hour_fail = 0
        return True, gained

    def hour_gone(self, cid: str, claim: dict, amount: int, during: str, **extra) -> bool:
        """1시간 보상이 목록에서 빠졌다. 우리가 누른 것이면 hour, 아니면 hour_external로 한 번만 적는다.
        돌려주는 값: 이번 차액을 5분 적립으로 적었는가."""
        hid = claim.get("claimId") or "?"
        ours = hid in self.clicked_claims
        first = hid not in self.hour_recorded
        gained = False
        if not first:  # 금액은 앞서 적었다. 이번 차액은 5분 적립이다
            gained = self.note_amount(cid, amount, "watch") > 0
        else:
            kind = "hour" if ours else "hour_external"
            detail = {"claim_amount": claim.get("amount"), "minutes_since_anchor": self._since_anchor(), "during": during,
                      "held_sec": round(time.monotonic() - self.hour_seen_at) if self.hour_seen_at else None,
                      "seen_min": self.seen_min(hid), **extra}
            lb = self.seen_min_at_least(hid)
            if lb is not None:
                detail["seen_min_at_least"] = lb
            need = as_int(claim.get("amount"))
            inc = 0 if self.last_amount is None else amount - self.last_amount
            if inc > 0 and inc >= need:
                delta = self.note_amount(cid, amount, kind, **detail)
                self.hour_recorded.add(hid)
            else:  # 금액이 늦게 바뀌거나, 아무도 받지 못하고 목록에서 사라졌다(실측)
                gained = self.note_amount(cid, amount, "watch") > 0
                delta = 0
                self.hour_amount_pending = (hid, kind, detail)
                self.hour_pending_polls = HOUR_PENDING_POLLS
                self.hour_recorded.add(hid)
            if ours and delta > 0:
                log.info(f"1시간 보상 받음 +{delta}", extra={"event": "hour_claimed", "fields": {"during": during}})
                if self.cfg.notify_hourly:
                    self.notify("hour", f"1시간 보상 +{delta} ({self.ch_label(cid)}, 보유 {amount})")
            elif delta > 0:
                self.store.add_event("hour_external_seen", cid, gained=delta, during=during)
                log.warning("1시간 보상이 다른 곳에서 받아진 것 같습니다", extra={"event": "hour_external"})
            self.hour_anchor = now_iso()
            self.just_claimed = True  # after_claim 전환과 보상 직후 정리를 이 시점에 한다
        if ours:
            self.hour_fail = 0
            self.selector_broken = False
        self.prev_hour_claim = None
        self.hour_seen_at = None
        return gained

    async def claim_pending(self, cid: str) -> None:
        """채널을 떠나기 전에 보이던 1시간 보상(보류 중 포함)을 받는다. 이미 누른 것은 다시 누르지 않는다."""
        c = self.prev_hour_claim
        if c is None or (c.get("claimId") or "?") in self.clicked_claims or self.tab is None or not self.tab.alive():
            return
        try:
            await self.claim_hour(cid, c)
        except Exception:
            pass

    def seen_min(self, hid: str) -> float | None:
        """1시간 보상을 처음 본 지 몇 분(모르면 None). 목록에서 빠진 순간에 재어 만료 판단에 쓴다."""
        first = self.hour_first_seen.get(hid)
        return round((time.time() - first) / 60, 1) if first else None

    def seen_min_at_least(self, hid: str) -> float | None:
        """처음 본 시각을 모르는 물려받은 보상(세션 시작 때 이미 목록에 있음)의 나이 하한: 세션을 연 지 몇 분."""
        if self.hour_first_seen.get(hid) is not None or hid not in self.inherited_claims or not self.session_wall:
            return None
        return round((time.time() - self.session_wall) / 60, 1)

    def _since_anchor(self) -> float | None:
        if not self.hour_anchor:
            return None
        return round((datetime.now(KST) - datetime.fromisoformat(self.hour_anchor)).total_seconds() / 60, 1)

    async def on_accrual(self, cid: str, tr: str | None) -> None:
        """적립 감지가 알릴 일을 돌려줄 때. '동시 시청'으로 단정하지 않고 단서만 모은다."""
        if tr in (None, "ok"):
            return
        mono = time.monotonic()
        acc = self.accrual
        if tr == "suspect":
            if self.acc_baseline is None:
                self.acc_baseline = self.store.latest_balances_id()  # 회차 앞의 잔액 기록
            clues = await self.accrual_clues(cid)
            self.info["accrual_clues"] = clues
            self.store.add_event("accrual_suspect", cid, eligible_min=round(acc.eligible / 60, 1), **clues)
            log.warning("5분 적립이 멈춘 것 같습니다(의심)", extra={"event": "accrual_suspect", "fields": clues})
        elif tr == "stalled":
            clues = await self.accrual_clues(cid)
            self.info["accrual_clues"] = clues
            mins = acc.episode_minutes(mono)
            self.store.add_event("accrual_stalled", cid, minutes=mins, **clues)
            log.warning(f"5분 적립 정지 {mins}분", extra={"event": "accrual_stalled", "fields": clues})
        elif tr == "recovered":
            mins = acc.last_episode_min
            self.store.add_event("accrual_recovered", cid, minutes=mins, notified=acc.last_episode_notified)
            log.info(f"5분 적립이 다시 들어옴({mins}분 만)", extra={"event": "accrual_recovered"})
            if acc.last_episode_notified:
                # 정지 알림('accrual')과 종류를 나눈다. 같은 종류면 30분 조용히 구간에 걸려 버려진다(실측)
                self.notify("accrual_ok", f"5분 적립이 다시 들어옵니다({self.ch_label(cid)}, {mins}분 만).")
            self.info.pop("accrual_clues", None)
            self.acc_baseline = None
        elif tr == "unknown":
            self.store.add_event("accrual_unknown", cid)

    def notify_stall(self, cid: str) -> None:
        clues = self.info.get("accrual_clues") or {}
        hint = ""
        if clues.get("logged_in") is False:
            hint = " 로그인이 풀렸습니다."
        elif clues.get("foreign"):
            top = ", ".join(f"{self.ch_label(c)} +{v}" for c, v in list(clues["foreign"].items())[:3])
            hint = f" 같은 계정으로 다른 채널에 적립 중({top}). 다른 기기에서 보고 있을 수 있습니다."
        elif clues.get("power_active") is False:
            hint = " 이 채널의 통나무 파워가 꺼졌습니다."
        mins = self.accrual.episode_minutes(time.monotonic())
        self.notify("accrual", f"{self.ch_label(cid)}: 재생은 정상인데 5분 적립이 약 {mins}분째 없습니다.{hint}")

    async def accrual_clues(self, cid: str) -> dict:
        clues: dict = {"power_active": self.power_active}
        login = chzzk.parse_logged_in(await self.fetch(chzzk.USER_STATUS))
        if login.get("ok"):
            clues["logged_in"] = bool(login.get("logged_in"))
            self.info["login"] = {"ok": clues["logged_in"], "at": now_iso()}
        await self.snapshot_balances(force=True)
        clues["foreign"] = self.store.foreign_gain(self.acc_baseline, exclude=cid)
        return clues

    def note_amount(self, cid: str, amount: int, kind: str, **detail) -> int:
        """늘어난 만큼을 기록하고 그 양을 돌려준다."""
        delta = 0 if self.last_amount is None else amount - self.last_amount
        self.last_amount = amount
        self.info["balance"] = amount
        if delta > 0:
            self.store.add_event(kind, cid, amount=delta, balance_after=amount, **detail)
            if self.session_id:
                self.store.add_session_gain(self.session_id, delta)
            log.info(f"통나무 +{delta} ({kind})", extra={"event": kind, "fields": {"balance": amount, **detail}})
        return delta

    def settle_pending_hour(self, cid: str, amount: int) -> bool:
        """목록에서 빠진 1시간 보상의 금액을 기다린다. 보상 금액만큼 늘어야 그 보상으로 적는다.
        덜 늘면 5분 적립으로 적고, 정한 횟수 안에 들어오지 않으면 받지 못한 보상으로 끝낸다: 빠질 때 처음 본 지
        HOUR_EXPIRE_MIN분 이상이면 hour_expired(1시간 안에 받지 못해 만료. 처음 본 시각을 모르는 물려받은 보상은
        세션을 연 지 몇 분인지를 하한으로 쓴다), 아니거나 모르면 hour_vanished.
        돌려주는 값: 이번 차액을 5분 적립으로 적었는가."""
        hid, kind, detail = self.hour_amount_pending
        need = as_int(detail.get("claim_amount"))
        inc = 0 if self.last_amount is None else amount - self.last_amount
        if inc > 0 and inc >= need:
            self.hour_amount_pending = None
            self.note_amount(cid, amount, kind, **detail)
            if kind == "hour_external":
                self.store.add_event("hour_external_seen", cid, gained=inc, during="late")
            return False
        gained = self.note_amount(cid, amount, "watch") > 0
        self.hour_pending_polls -= 1
        if self.hour_pending_polls <= 0:
            self.hour_amount_pending = None
            ours = kind == "hour"
            seen = detail.get("seen_min")
            lb = detail.get("seen_min_at_least")
            # 처음 본 시각을 모르는 물려받은 보상도 세션을 연 지 55분이 넘게 보였으면 실제 나이도 그 이상이다
            expired = (seen is not None and seen >= HOUR_EXPIRE_MIN) or (seen is None and (lb or 0) >= HOUR_EXPIRE_MIN)
            ev = "hour_expired" if expired else "hour_vanished"
            extra = {"seen_min_at_least": lb} if lb is not None else {}
            self.store.add_event(ev, cid, claim_amount=need or None, ours=ours, inherited=hid in self.inherited_claims,
                                 held_sec=detail.get("held_sec"), seen_min=seen, **extra)
            age = f"처음 본 지 {seen}분" if seen is not None else f"세션 시작 뒤 {lb}분 넘게 보임"
            if expired:
                why = "눌렀으나 반영 안 됨" if ours else "1시간 안에 안 누름"
                log.warning(f"받지 못하고 만료된 1시간 보상({age}, {why})",
                            extra={"event": ev, "fields": {"ours": ours, "seen_min": seen, "seen_min_at_least": lb}})
            else:
                log.warning("1시간 보상이 목록에서 사라졌지만 금액이 늘지 않았습니다(받지 못한 보상)",
                            extra={"event": ev, "fields": {"ours": ours}})
            if ours and expired:  # 알림은 hour_vanished와 같은 규칙(우리가 누른 보상일 때만)
                self.notify("hour_expired", f"1시간 보상이 받아지지 않고 만료됐습니다({self.ch_label(cid)}, {age}).")
            elif ours:
                self.notify("hour_vanished", f"1시간 보상 버튼을 눌렀지만 통나무가 늘지 않았습니다({self.ch_label(cid)}).")
        return gained

    async def claim_hour(self, cid: str, claim: dict) -> None:
        hid = claim.get("claimId") or "?"
        found = await self.tab.evaluate(chzzk.POWER_BUTTONS) or {}
        btn = chzzk.pick_button(found.get("buttons") or [])
        clicked = False
        if btn is not None:
            clicked = bool(await self.tab.evaluate(chzzk.CLICK_POWER, btn["idx"]))
            if clicked:
                self.clicked_claims[hid] = time.monotonic()
            await asyncio.sleep(5)
        lp = chzzk.parse_log_power(await self.fetch(chzzk.log_power_url(cid)))
        if not lp or lp["amount"] is None:
            return
        still = any(c.get("claimType") == chzzk.WATCH_1_HOUR and (c.get("claimId") or "?") == hid for c in lp["claims"])
        if not still:
            self.hour_gone(cid, claim, lp["amount"], "claim", button=btn and btn.get("text"))
            return
        # 아직 목록에 있다. 누른 뒤 금액만 먼저 바뀌었으면 그 금액을 1시간 보상으로 적는다(목록은 늦게 빠짐)
        base = claim.get("amount") or 0
        if (clicked and hid not in self.hour_recorded and self.last_amount is not None and base
                and lp["amount"] - self.last_amount >= base):
            self.note_amount(cid, lp["amount"], "hour", claim_amount=base, during="claim_amount_first",
                             minutes_since_anchor=self._since_anchor(), button=btn and btn.get("text"))
            self.hour_recorded.add(hid)
            self.hour_anchor = now_iso()
            self.just_claimed = True
            self.hour_fail = 0
            self.selector_broken = False
            return
        self.note_amount(cid, lp["amount"], "watch")
        if clicked:
            return  # 눌렀으니 목록 반영을 기다린다(다음 조회의 hour_gone이 적는다)
        elsewhere = hid in self.inherited_claims or self.accrual.state in ("suspect", "stalled")
        if elsewhere:
            # 세션 시작 전에 생긴 보상이거나 다른 세션이 적립 자리를 쥐고 있다. 버튼이 이 탭에 안 뜨는 것이
            # 셀렉터 고장이 아니다(실제 오경보 사례). 한 번만 적고 셀렉터 경보로 세지 않는다.
            if hid not in self.hour_not_here:
                self.hour_not_here.add(hid)
                self.store.add_event("hour_not_here", cid, claim_amount=claim.get("amount"),
                                     inherited=hid in self.inherited_claims, accrual=self.accrual.state)
                log.info("1시간 보상이 목록에 있지만 이 탭에 버튼이 없습니다(다른 세션 몫으로 봄)",
                         extra={"event": "hour_not_here"})
            self.notify_elsewhere(cid, hid)
            return
        self.hour_fail += 1
        log.warning(f"1시간 보상 버튼을 누르지 못함({self.hour_fail}번째)",
                    extra={"event": "hour_failed", "fields": {"found": len(found.get("buttons") or []), "clicked": clicked}})
        if self.hour_fail >= HOUR_FAIL_LIMIT and not self.selector_broken:
            self.selector_broken = True
            fx = self.data / "fixtures"
            fx.mkdir(exist_ok=True)
            stamp = datetime.now(KST).strftime("%Y%m%d-%H%M%S")
            try:
                html = await self.tab.evaluate(chzzk.ASIDE_HTML)
                if html:
                    (fx / f"selector-broken-{stamp}.html").write_text(html)
                await self.tab.screenshot(fx / f"selector-broken-{stamp}.png")
            except Exception:
                pass
            self.store.add_event("selector_broken", cid, candidates=found.get("buttons"), fixture=stamp)
            log.error("1시간 보상 버튼 셀렉터가 깨진 것 같습니다", extra={"event": "selector_broken"})
            self.notify("selector_broken", f"1시간 보상 버튼을 {self.hour_fail}번 연속 누르지 못했습니다({self.ch_label(cid)}). "
                                           "치지직 화면 구조가 바뀌었을 수 있습니다.")

    def notify_elsewhere(self, cid: str, hid: str) -> None:
        """선택 알림(기본 끔): 1시간 보상이 다른 기기(세션) 쪽에 떠 있다. 보상(claimId)마다 한 번, 보내기에 성공했을 때만
        보낸 것으로 친다. 채널을 옮겼다 돌아와도 보낸 보상은 다시 보내지 않는다. 받을 시각은 처음 본 시각 + 60분(모르면 뺀다).
        - 알림 채널이 설정돼 있지 않으면 보낸 것으로 치지 않는다(나중에 설정하면 다음 조회에서 보낸다).
        - 보내기가 모두 실패하면 ELSEWHERE_RETRY_SEC 뒤에 다시, 보상마다 ELSEWHERE_TRIES번까지. 마감(처음 본 시각+60분)이
          지났으면 보내지 않는다. 보내는 동안 같은 보상은 다시 보내지 않는다."""
        if not self.cfg.notify_hour_elsewhere or hid in self.elsewhere_notified or hid in self.elsewhere_sending:
            return
        if not self.notifier.configured():
            return
        now = time.time()
        tries, next_at = self.elsewhere_retry.get(hid, (0, 0.0))
        if tries >= ELSEWHERE_TRIES or now < next_at:
            return
        first = self.hour_first_seen.get(hid)
        if first and now >= first + 3600:
            return
        until = f"약 {datetime.fromtimestamp(first + 3600, KST).strftime('%H:%M')}까지 " if first else ""
        text = (f"[chzzk-log-ssalmuk] {self.ch_label(cid)}: 1시간 보상이 다른 기기(세션) 쪽에 떠 있습니다. "
                f"{until}그 기기에서 받으세요.")
        self.elsewhere_sending.add(hid)
        task = asyncio.create_task(self._send_elsewhere(hid, text))
        self.elsewhere_tasks.add(task)
        task.add_done_callback(self.elsewhere_tasks.discard)

    async def _send_elsewhere(self, hid: str, text: str) -> None:
        try:
            res = await self.notifier.send("hour_elsewhere", text)
        except Exception as e:  # noqa: BLE001 - 실패로 세고 다시 보낸다
            res = {"error": type(e).__name__}
        finally:
            self.elsewhere_sending.discard(hid)
        if any(v == "ok" for v in res.values()):  # 한 곳이라도 받았으면 끝(다시 보내지 않는다)
            self.elsewhere_notified[hid] = time.time()
            self.elsewhere_retry.pop(hid, None)
            while len(self.elsewhere_notified) > ELSEWHERE_KEEP:
                self.elsewhere_notified.pop(next(iter(self.elsewhere_notified)))
        elif res.get("skipped") == "not_configured":
            pass  # 그 사이 알림 설정이 지워졌다. 설정되면 다음 조회에서 보낸다
        else:
            tries = self.elsewhere_retry.pop(hid, (0, 0.0))[0] + 1
            self.elsewhere_retry[hid] = (tries, time.time() + ELSEWHERE_RETRY_SEC)
            while len(self.elsewhere_retry) > ELSEWHERE_KEEP:
                self.elsewhere_retry.pop(next(iter(self.elsewhere_retry)))

    async def claim_other(self, cid: str, claim: dict) -> None:
        tries = self.claim_tries.get(claim["claimId"], 0)
        if tries >= CLAIM_TRY_LIMIT:
            return  # 같은 보상을 계속 PUT하지 않는다(비공식 API)
        self.claim_tries[claim["claimId"]] = tries + 1
        resp = await self.fetch(chzzk.claim_url(cid, claim["claimId"]), method="PUT")
        lp = chzzk.parse_log_power(await self.fetch(chzzk.log_power_url(cid)))
        if lp and lp["amount"] is not None:
            self.note_amount(cid, lp["amount"], "claim", claim_type=claim.get("claimType"), status=resp.get("status"))
        if resp.get("status") != 200:
            log.warning(f"대기 보상 수령 실패 {claim.get('claimType')} {resp.get('status')}", extra={"event": "claim_failed"})

    # ---- 관리 화면 명령 ----

    async def handle_commands(self) -> None:
        while not self.commands.empty():
            name, kw, fut = self.commands.get_nowait()
            try:
                result = await self.run_command(name, **kw)
            except (Restart, Leave):
                if not fut.done():
                    fut.set_result({"ok": True, "note": "Chrome을 다시 띄웁니다"})
                raise
            except Exception as e:
                result = {"ok": False, "error": f"{type(e).__name__}"}
            if not fut.done():
                fut.set_result(result)

    async def run_command(self, name: str, **kw) -> dict:
        if name == "shot":
            await self.screenshot()
            return {"ok": True, "at": self.info.get("shot_at")}
        if name == "reload":
            self.store.add_event("manual", self.cur, action="reload")
            await self.load_page(reload=True)
            return {"ok": True}
        if name == "restart":
            self.store.add_event("manual", self.cur, action="restart")
            raise Restart("사용자 요청")
        if name == "capture":
            return self.start_capture(float(kw.get("minutes") or 10))
        if name == "test":
            kind = kw.get("kind")
            self.store.add_event("test", self.cur, kind=kind, label=kw.get("label"))
            log.warning(f"시험: {kind}", extra={"event": "test", "fields": {"kind": kind}})
            if kind == "pause":  # 영상만 멈춤 → play()로 풀린다
                await self.tab.evaluate("() => document.querySelectorAll('video').forEach(v => v.pause())")
            elif kind == "stuck":  # play()를 막아 새로고침까지 가게 한다
                await self.tab.evaluate("() => document.querySelectorAll('video').forEach(v => "
                                        "{ v.pause(); v.play = () => Promise.resolve(); })")
            elif kind == "kill":  # Chrome 프로세스를 죽인다 → 재시작
                killed = kill_chrome()
                return {"ok": True, "killed": killed}
            elif kind == "logout":  # 브라우저 쿠키만 지운다(로그아웃 주소는 부르지 않는다) → 10분 안 로그인 확인에서 잡힘
                await self.tab.clear_cookies()
            elif kind == "mark":  # 시험 구간 경계 표시(판정에 쓴다)
                self.store.add_event("mark", self.cur, label=kw.get("label") or "")
            elif kind == "balances":  # 경계 잔액을 바로 남긴다
                await self.snapshot_balances(force=True)
                return {"ok": True, "balances": self.info.get("balances")}
            elif kind == "no_accrual":  # 적립 정지 흉내(감지기 시험). 1시간 보상이 보이면 흉내를 멈춘다
                self.sim_no_accrual_until = time.time() + 60 * max(1, min(40, int(kw.get("minutes") or 20)))
            elif kind == "offline":  # 지금 채널을 방송이 끝난 것처럼 다룬다(시험 표시)
                self.sim_offline[self.cur] = time.time() + SIM_OFFLINE_SEC
                self.live_at = 0
            else:
                return {"ok": False, "error": "알 수 없는 시험"}
            return {"ok": True}
        return {"ok": False, "error": "알 수 없는 명령"}

    # ---- 요청 기록 조사: 재생 중 요청 기록(주소·방식·시각만) ----

    def start_capture(self, minutes: float) -> dict:
        if self.capture and self.capture.get("running"):
            return {"ok": False, "error": "이미 기록 중입니다"}
        minutes = max(1.0, min(CAPTURE_MAX_MIN, minutes))
        stamp = datetime.now(KST).strftime("%Y%m%d-%H%M%S")
        self.capture = {"running": True, "id": stamp, "minutes": minutes, "started": now_iso(), "channel": self.cur}
        self.capture_task = asyncio.create_task(self._capture(stamp, minutes), name="capture")
        return {"ok": True, "id": stamp}

    async def _capture(self, stamp: str, minutes: float) -> None:
        out_dir = self.data / "capture"
        out_dir.mkdir(exist_ok=True)
        rows: list[dict] = []
        status_by_id: dict[str, int] = {}
        t0 = time.monotonic()
        conn = None
        try:
            url = f"ws://127.0.0.1:{self.tab.port}/devtools/page/{self.tab.target_id}"
            conn = await Conn(url).open()

            def on_req(p: dict) -> None:
                req = p.get("request") or {}
                u = (req.get("url") or "").split("#")[0]
                if not u.startswith("http"):
                    return
                host_path, _, q = u.partition("?")
                rows.append({"id": p.get("requestId"), "t": round(time.monotonic() - t0, 2), "method": req.get("method"),
                             "type": p.get("type"), "url": redact_path(host_path), "query": _QUERY_VALUE.sub("=", q)[:300]})

            conn.on("Network.requestWillBeSent", on_req)

            def on_resp(p: dict) -> None:
                status_by_id[p.get("requestId", "")] = (p.get("response") or {}).get("status")

            conn.on("Network.responseReceived", on_resp)
            # 본문은 받지 않는다(버퍼 0). 끝나면 연결을 닫아 도메인도 꺼진다.
            await conn.call("Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0})
            await asyncio.sleep(minutes * 60)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.capture["error"] = type(e).__name__
        finally:
            if conn is not None:
                await conn.close()
            for r in rows:
                r["status"] = status_by_id.get(r.pop("id", None) or "")
            (out_dir / f"{stamp}.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
            summary = summarize_capture(rows, time.monotonic() - t0)
            (out_dir / f"{stamp}.summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
            self.capture.update(running=False, ended=now_iso(), requests=len(rows))
            log.info(f"요청 기록 끝 {len(rows)}개", extra={"event": "capture_done", "fields": {"id": stamp}})

    # ---- 일일 요약 ----

    async def daily_loop(self) -> None:
        prev: datetime | None = None  # 앞 확인 시각(오류가 나면 옮기지 않아 다음 확인에서 다시 본다)
        while True:
            try:
                await asyncio.sleep(30)
                now = datetime.now(KST)
                await self.daily_tick(now, prev)
                prev = now
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("일일 요약 오류", extra={"event": "daily_error"})
                await asyncio.sleep(600)

    async def daily_tick(self, now: datetime, prev: datetime | None) -> str | None:
        """요약 시각을 이 프로세스가 지나가는 것을 봤을 때 보낸다. 시각이 지난 뒤에 요약을 켜거나 시각을 바꾼 날,
        처음 띄운 날은 보낸 것으로 친다(설정하자마자 요약이 나가지 않게). 앱이 꺼진 사이 시각이 지났으면 어제
        요약을 보낸 기록이 있을 때만 따라잡는다. 돌려주는 값: sent | skipped | None(할 일 없음)."""
        cfg = self.read_config()
        if not cfg.daily_summary:
            return None
        hh, mm = map(int, cfg.daily_summary.split(":"))
        at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if now < at:
            return None
        mark = self.state_dir / "daily.json"
        today = now.strftime("%Y-%m-%d")
        try:
            d = json.loads(mark.read_text())
            done = d.get("sent_for") if isinstance(d, dict) else None  # 손으로 고쳐 객체가 아니면 '안 보냄'으로 본다
        except (OSError, ValueError):
            done = None
        if done == today:
            return None
        yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        crossed = prev is not None and prev < at     # 시각 전부터 돌고 있었다
        missed = prev is None and done == yday       # 막 다시 떴고 어제까지는 보냈다
        if not (crossed or missed):
            mark.write_text(json.dumps({"sent_for": today, "day": yday, "at": now_iso(), "skipped": "set_after_time"}))
            log.info("일일 요약: 시각이 지난 뒤 켜졌거나 처음 띄운 날이라 오늘은 보내지 않음",
                     extra={"event": "daily_skip", "fields": {"day": yday}})
            return "skipped"
        text = self.daily_text(yday)
        res = await self.notifier.send("daily", text)
        self.store.add_event("daily_summary", None, day=yday, result=res)
        mark.write_text(json.dumps({"sent_for": today, "day": yday, "at": now_iso(), "result": res}))
        return "sent"

    def report_scope(self) -> set[str] | None:
        """일일 요약에 넣을 채널: 설정 채널과 팔로잉(팔로우에 없는 채널의 통나무는 집계하지 않는다).
        팔로잉 목록을 한 번도 받지 못했으면 설정 채널만 쓴다."""
        return {c["id"] for c in self.cfg.channels} | self.follow_all

    def daily_text(self, day: str) -> str:
        s = self.store.day_summary(day, self.report_scope())
        ext = f", 그중 다른 곳에서 {s['hour_external_claims']}회" if s.get("hour_external_claims") else ""
        lines = [f"[chzzk-log-ssalmuk] {day} 요약",
                 f"획득 +{s['total']:,} (1시간 보상 {s['hour_claims'] + s.get('hour_external_claims', 0)}회{ext}, 시청 약 {s['watch_minutes']}분)"]
        for cid, d in sorted(s["channels"].items(), key=lambda x: -x[1]["total"]):
            parts = [f"시청 {d.get('watch', 0)}", f"1시간 {d.get('hour', 0) + d.get('hour_external', 0)}", f"기타 {d.get('claim', 0)}"]
            if d.get("hour_external"):
                parts.append(f"그중 다른 곳에서 받은 1시간 {d['hour_external']}")
            lines.append(f"- {self.ch_label(cid)}: +{d['total']:,} ({', '.join(parts)})")
        chk = s["check"]
        if chk is None:
            lines.append("balances 대조: 그날 앞뒤 잔액 기록이 없어 하지 못함")
        else:
            bad = [cid for cid, v in chk["channels"].items() if not v["match"]]
            lines.append("balances 대조: " + ("일치" if not bad else
                         "불일치 " + ", ".join(f"{self.ch_label(c)}(기록 {chk['channels'][c]['recorded']}, "
                                               f"잔액 차이 {chk['channels'][c]['balances_diff']})" for c in bad)))
        if chk and chk.get("unrecorded"):
            u = chk["unrecorded"]
            lines.append(f"다른 곳에서 쌓인 통나무 +{sum(u.values()):,} (채널 {len(u)}개, 시청기 기록 밖)")
        if s.get("accrual_stalls"):
            lines.append(f"적립 정지 {s['accrual_stalls']}회(재생은 정상인데 5분 적립이 없던 구간)")
        if s.get("hour_expired") or s.get("hour_vanished"):
            parts = []
            if s.get("hour_expired"):
                parts.append(f"만료 {s['hour_expired']}회(1시간 안에 받지 못함)")
            if s.get("hour_vanished"):
                parts.append(f"그 밖에 사라짐 {s['hour_vanished']}회")
            lines.append("받지 못한 1시간 보상: " + ", ".join(parts))
        if s["balances_total"] is not None:
            note = f", 팔로잉·설정 밖 {s['balances_excluded']}개 채널은 뺌" if s.get("balances_excluded") else ""
            fol = "" if self.follow_known else " (팔로잉 목록을 아직 받지 못해 설정 채널과 시청기가 기록한 채널만)"
            lines.append(f"수집 채널 보유 {s['balances_total']:,} (채널 {s['balances_channels']}개{note}){fol}")
        return "\n".join(lines)


def summarize_capture(rows: list[dict], span: float) -> dict:
    """같은 (방식, 주소 꼴)끼리 묶어 횟수와 간격을 본다. 주기적으로 나가는 요청(하트비트 후보)을 찾는 용도."""
    groups: dict[str, list[float]] = {}
    statuses: dict[str, dict[str, int]] = {}
    for r in rows:
        key = f"{r['method']} {_NUM.sub('/{n}', _HEX.sub('{ch}', r['url']))}"
        if re.search(r"\.(m4s|m4v|m4a|ts|mp4|aac|m3u8)$", r["url"]):
            key = f"{r['method']} (영상 {r['url'].rsplit('.', 1)[1]})"
        groups.setdefault(key, []).append(r["t"])
        st = str(r.get("status")) if r.get("status") is not None else "-"
        statuses.setdefault(key, {})[st] = statuses.setdefault(key, {}).get(st, 0) + 1
    out = []
    for key, ts in groups.items():
        gaps = [b - a for a, b in zip(ts, ts[1:])]
        gaps.sort()
        out.append({"key": key, "count": len(ts), "first": ts[0], "last": ts[-1],
                    "median_gap": round(gaps[len(gaps) // 2], 1) if gaps else None,
                    "max_gap": round(gaps[-1], 1) if gaps else None,
                    "status": statuses.get(key, {})})
    out.sort(key=lambda x: -x["count"])
    return {"span_sec": round(span), "requests": len(rows), "groups": out}


def kill_chrome() -> int:
    n = 0
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            if (p / "comm").read_text().strip() == "chrome":
                cmd = (p / "cmdline").read_bytes()
                if b"--type=" not in cmd:  # 브라우저 본 프로세스만
                    os.kill(int(p.name), signal.SIGKILL)
                    n += 1
        except (OSError, ValueError):
            pass
    return n


def container_memory_mb() -> int | None:
    """컨테이너가 실제로 쓰는 메모리(MB). 되돌려 받을 수 있는 파일 캐시는 뺀다(anon + shmem + kernel)."""
    try:
        stat = dict(line.split() for line in Path("/sys/fs/cgroup/memory.stat").read_text().splitlines())
        return round(sum(int(stat.get(k, 0)) for k in ("anon", "shmem", "kernel")) / 1048576)
    except (OSError, ValueError):
        pass
    try:
        return round(int(Path("/sys/fs/cgroup/memory.current").read_text()) / 1048576)
    except (OSError, ValueError):
        return None
