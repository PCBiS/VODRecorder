"""치지직 페이지 안에서 쓰는 JS 조각과 응답 해석.

API 호출은 Python에서 직접 하지 않고 라이브 탭 안에서 fetch(credentials: 'include')로 보낸다.
쿠키·UA·IP가 시청 트래픽과 같아진다.
"""

from __future__ import annotations

import math
import re
from typing import Any

API = "https://api.chzzk.naver.com"
USER_STATUS = "https://comm-api.game.naver.com/nng_main/v1/user/getUserStatus"
WATCH_1_HOUR = "WATCH_1_HOUR"
# 보상 ID는 주소 경로에 그대로 들어가므로 이 모양만 받는다(경로·질의 문자를 섞어 다른 API를 부르지 못하게)
CLAIM_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def live_url(channel_id: str) -> str:
    return f"https://chzzk.naver.com/live/{channel_id}"


def log_power_url(channel_id: str) -> str:
    return f"{API}/service/v1/channels/{channel_id}/log-power"


def live_status_url(channel_id: str) -> str:
    return f"{API}/polling/v2/channels/{channel_id}/live-status"


def subscription_url(channel_id: str) -> str:
    return f"{API}/service/v1/channels/{channel_id}/subscription"


def channel_url(channel_id: str) -> str:
    return f"{API}/service/v1/channels/{channel_id}"


def claim_url(channel_id: str, claim_id: str) -> str:
    if not isinstance(claim_id, str) or not CLAIM_ID.fullmatch(claim_id):
        raise ValueError("claimId 모양이 아님")
    return f"{API}/service/v1/channels/{channel_id}/log-power/claims/{claim_id}"


_CHANNEL_HEX = re.compile(r"[0-9a-f]{32}")


MAX_AMOUNT = 10 ** 15  # 금액 상한. 이보다 크면 깨진 응답으로 본다(SQLite INTEGER 범위 안)


def number(v: Any) -> int | float | None:
    """응답의 금액 필드: bool이 아닌 유한한 숫자이고 절댓값이 MAX_AMOUNT 이하인 것만 받는다(나머지는 None)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v if abs(v) <= MAX_AMOUNT else None


def _items(v: Any) -> list:
    """응답 안 목록 필드: 목록이 아니면 빈 목록."""
    return v if isinstance(v, list) else []


def clean_claim_id(v: Any) -> str | None:
    """응답의 claimId를 문자열로 바꾸고 모양을 확인한다. 맞지 않으면 None(받지 않는다)."""
    if type(v) is int and v >= 0:
        v = str(v)
    return v if isinstance(v, str) and CLAIM_ID.fullmatch(v) else None


# 로그인한 탭에서 사이트가 보내는 요청과 공개된 확장 프로그램으로 확인한 주소
BALANCES = f"{API}/service/v1/log-power/balances"
FOLLOWINGS = f"{API}/service/v1/channels/followings?page=0&size=505&sortType=FOLLOW"
FOLLOWINGS_LIVE = f"{API}/service/v1/channels/followings/live"


# 탭이 뒤에 있어도 플레이어가 멈추지 않게 visibility를 "보이는 상태"로 고정한다.
INIT_SCRIPT = r"""
(() => {
  try {
    Object.defineProperty(Document.prototype, 'hidden', { get() { return false; }, configurable: true });
    Object.defineProperty(Document.prototype, 'visibilityState', { get() { return 'visible'; }, configurable: true });
    Document.prototype.hasFocus = function () { return true; };
    const orig = EventTarget.prototype.addEventListener;
    EventTarget.prototype.addEventListener = function (type, ...rest) {
      if ((type === 'visibilitychange' || type === 'blur') && (this === document || this === window)) return;
      return orig.call(this, type, ...rest);
    };
  } catch (e) {}
})();
"""

FETCH_JSON = r"""
async (url) => {
  try {
    const r = await fetch(url, { credentials: 'include' });
    const text = await r.text();
    let json = null;
    try { json = JSON.parse(text); } catch (e) {}
    return { status: r.status, json };
  } catch (e) {
    return { error: String(e) };
  }
}
"""

# 대기 보상 수령(PUT) 같은 쓰기 요청. 탭 안에서 보낸다.
FETCH_METHOD = r"""
async ({ url, method }) => {
  try {
    const r = await fetch(url, { method, credentials: 'include' });
    const text = await r.text();
    let json = null;
    try { json = JSON.parse(text); } catch (e) {}
    return { status: r.status, json };
  } catch (e) {
    return { error: String(e) };
  }
}
"""

# 영상 요소가 여럿이면(광고) 가장 많이 재생된 것을 본 영상으로 본다.
VIDEO_STATE = r"""
() => {
  const vids = Array.from(document.querySelectorAll('video'));
  const v = vids.sort((a, b) => b.currentTime - a.currentTime)[0];
  const base = { hidden: document.hidden, visibility: document.visibilityState, url: location.href };
  if (!v) return { ...base, video: false };
  return { ...base, video: true, videos: vids.length, t: v.currentTime, paused: v.paused, muted: v.muted, volume: v.volume,
           w: v.videoWidth, h: v.videoHeight, ready: v.readyState, ended: v.ended };
}
"""

# 영상 조각 트래픽을 페이지의 resource timing으로 센다(Playwright 응답 이벤트는 객체가 쌓여 상시 시청에 쓰지 않는다).
MEDIA_BYTES = r"""
() => {
  try { if (!window.__cwRT) { performance.setResourceTimingBufferSize(2000); window.__cwRT = true; } } catch (e) {}
  const out = { kb: 0, n: 0, sized: 0, tracks: {} };
  for (const e of performance.getEntriesByType('resource')) {
    if (!/\.(m4s|m4v|m4a|ts|mp4|aac)(\?|$)/.test(e.name)) continue;
    out.n++;
    const size = e.transferSize || e.encodedBodySize || 0;
    if (size) { out.sized++; out.kb += size / 1024; }
    const m = e.name.match(/\/(\d{3,4})p\//);
    const k = m ? m[1] : '?';
    out.tracks[k] = (out.tracks[k] || 0) + 1;
  }
  out.kb = Math.round(out.kb);
  try { performance.clearResourceTimings(); } catch (e) {}
  return out;
}
"""

# 메모리 진단: JS 힙, DOM 노드 수, 채팅 줄 수, 영상 버퍼 길이(초).
PAGE_METRICS = r"""
() => {
  const out = { nodes: document.getElementsByTagName('*').length };
  try { out.heap_mb = Math.round(performance.memory.usedJSHeapSize / 1048576); } catch (e) {}
  const aside = document.querySelector('aside#aside-chatting');
  out.chat_nodes = aside ? aside.getElementsByTagName('*').length : null;
  const v = Array.from(document.querySelectorAll('video')).sort((a, b) => b.currentTime - a.currentTime)[0];
  if (v && v.buffered && v.buffered.length) {
    out.buffered_sec = Math.round(v.buffered.end(v.buffered.length - 1) - v.buffered.start(0));
    out.buffer_ranges = v.buffered.length;
  }
  return out;
}
"""

# 프리롤·중간 광고 감지. SKIP(건너뛰기) 버튼은 보이는지만 기록하고 누르지 않는다.
AD_STATE = r"""
() => {
  const vis = (e) => !!(e.offsetWidth || e.offsetHeight);
  const adUi = Array.from(document.querySelectorAll('[class*="pzp-ad"], [class*="ad-click-through"]')).some(vis);
  const skip = Array.from(document.querySelectorAll('button, [role=button], div, span'))
    .filter((e) => vis(e) && e.children.length <= 2)
    .find((e) => /^(SKIP|건너뛰기|광고 건너뛰기)$/i.test((e.innerText || '').trim()));
  return { ad: adUi || !!skip, skip: !!skip };
}
"""

# 음소거를 풀고 볼륨을 맞춘다. volume < 0 이면 음소거(muted=true) 시험용.
APPLY_AUDIO = r"""
(volume) => {
  const v = document.querySelector('video');
  if (!v) return false;
  if (volume < 0) { v.muted = true; }
  else { v.muted = false; v.volume = volume; }
  if (v.paused) { v.play().catch(() => {}); }
  return true;
}
"""

BROWSER_FACTS = r"""
async () => {
  const out = { ua: navigator.userAgent, webdriver: navigator.webdriver, languages: navigator.languages,
                platform: navigator.platform, hw: navigator.hardwareConcurrency };
  try { out.brands = (navigator.userAgentData && navigator.userAgentData.brands || []).map(b => b.brand + '/' + b.version); } catch (e) {}
  try {
    const ctx = new AudioContext();
    out.audio_ctx_state = ctx.state; out.audio_sample_rate = ctx.sampleRate; ctx.close();
  } catch (e) { out.audio_ctx_error = String(e); }
  return out;
}
"""

# 1시간 보상 버튼 후보. 채팅 영역의 통나무 파워 버튼(클래스 접두어) 또는 문구로 찾는다.
POWER_BUTTONS = r"""
() => {
  const scope = document.querySelector('aside#aside-chatting');
  const roots = scope ? [scope, document] : [document];
  const seen = new Set();
  const out = [];
  roots.forEach((root, ri) => {
    root.querySelectorAll('button').forEach((b) => {
      if (seen.has(b)) return;
      seen.add(b);
      const cls = Array.from(b.classList);
      const text = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).replace(/\s+/g, ' ').trim();
      const byClass = cls.some((c) => c.startsWith('live_chatting_power_button__'));
      const byText = /(통나무|파워|1시간)/.test(text) && /받기/.test(text);
      if (byClass || byText) {
        out.push({ idx: out.length, in_aside: ri === 0 && !!scope, by_class: byClass, by_text: byText,
                   claim_word: /받기/.test(text), text: text.slice(0, 80), cls: cls.join(' ').slice(0, 200),
                   disabled: b.disabled, visible: !!(b.offsetWidth || b.offsetHeight) });
        b.setAttribute('data-cw-power-idx', String(out.length - 1));
      }
    });
  });
  return { aside: !!scope, buttons: out };
}
"""

CLICK_POWER = r"""
(idx) => {
  const b = document.querySelector(`[data-cw-power-idx="${idx}"]`);
  if (!b) return false;
  b.click();
  return true;
}
"""

ASIDE_HTML = r"""
() => {
  const a = document.querySelector('aside#aside-chatting');
  return a ? a.outerHTML : null;
}
"""


# ---- 화질 ----
# 플레이어 설정 > 해상도 메뉴에서 가장 낮은 항목을 고른다(재생 목록은 건드리지 않는다).
# 실측: 메뉴는 1080p(원본)·720p·480p·360p. 서버에 144p 트랙이 있어도 메뉴에는 없다.

SETTING_BUTTON = ".pzp-pc-setting-button"
QUALITY_ENTRY = ".pzp-setting-intro-quality"
QUALITY_ITEM = "li.pzp-ui-setting-quality-item"

QUALITY_ITEMS = r"""
() => Array.from(document.querySelectorAll('li.pzp-ui-setting-quality-item')).map((li, i) => {
  const text = (li.innerText || '').replace(/\s+/g, ' ').trim();
  const m = text.match(/(\d{3,4})p/);
  return { idx: i, text: text.slice(0, 40), height: m ? parseInt(m[1], 10) : null,
           checked: li.classList.contains('pzp-ui-setting-pane-item--checked') };
})
"""


def lowest_item(items: list[dict]) -> dict | None:
    with_h = [i for i in items if isinstance(i.get("height"), int)]
    return min(with_h, key=lambda i: i["height"]) if with_h else None


# ---- 144p 별도 시험(--quality 144p) ----
# 메뉴에 없는 144p 트랙을 쓰려고 플레이어가 받는 HLS master playlist를 고친다. 기본 경로가 아니다
# (기본은 메뉴 최저 360p, 144p는 별도 시험).
# drop: 원하는 높이 변형만 남긴다. rewrite: 변형 수·순서는 두고 모든 주소를 원하는 높이 주소로 바꾼다.

MASTER_PLAYLIST = re.compile(r"playlist\.m3u8(\?|$)")
MEDIA_SEGMENT = re.compile(r"\.(m4s|m4v|m4a|ts|mp4|aac)(\?|$)")
RENDITION = re.compile(r"/(\d{3,4})p/")
_RES = re.compile(r"RESOLUTION=(\d+)x(\d+)")
_BW = re.compile(r"BANDWIDTH=(\d+)")


def filter_master(body: str, height: int, how: str = "drop") -> tuple[str, int | None]:
    """(바꾼 본문, 고른 높이). master playlist가 아니거나 변형이 하나뿐이면 (원문, None)."""
    lines = body.splitlines()
    variants = []  # (STREAM-INF 줄, URI 줄, 높이, 대역폭)
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or lines[j].startswith("#")):
                j += 1
            if j < len(lines):
                r, b = _RES.search(line), _BW.search(line)
                variants.append((i, j, int(r.group(2)) if r else None, int(b.group(1)) if b else 0))
    if len(variants) < 2:
        return body, None
    exact = [v for v in variants if v[2] == height]
    keep = exact[0] if exact else min(variants, key=lambda v: v[3])
    if how == "rewrite":
        out = list(lines)
        for v in variants:
            out[v[1]] = lines[keep[1]]
    else:
        drop = {k for v in variants if v is not keep for k in (v[0], v[1])}
        out = [line for k, line in enumerate(lines) if k not in drop]
    return "\n".join(out) + ("\n" if body.endswith("\n") else ""), keep[2]


# ---- 응답 해석 ----

def content(resp: dict | None) -> dict | None:
    if not resp or resp.get("status") != 200:
        return None
    body = resp.get("json")
    if not isinstance(body, dict):
        return None
    c = body.get("content")
    return c if isinstance(c, dict) else None


def parse_log_power(resp: dict | None) -> dict[str, Any] | None:
    """claims[]는 claimId·claimType·amount만 쓴다. 보상이 생긴 시각 필드는 확인된 것이 없다(공개 자료, 확장 프로그램,
    시험 자료 모두 이 셋뿐). 1시간 보상의 나이는 시청기가 처음 본 시각으로 잰다(watcher.hour_first_seen)."""
    c = content(resp)
    if c is None:
        return None
    claims = []
    for item in _items(c.get("claims")):
        if isinstance(item, dict):
            claims.append({"claimId": clean_claim_id(item.get("claimId")), "claimType": item.get("claimType"),
                           "amount": number(item.get("amount"))})
    amount = c.get("amount")
    return {"amount": number(amount), "active": c.get("active"), "claims": claims}


def parse_live_status(resp: dict | None) -> str | None:
    c = content(resp)
    return c.get("status") if c else None


def parse_live_info(resp: dict | None) -> dict[str, Any] | None:
    """live-status 응답: 상태, 제목, 시청자 수."""
    c = content(resp)
    if not c:
        return None
    return {"status": c.get("status"), "title": c.get("liveTitle"), "viewers": viewers_of(c.get("status"), c.get("concurrentUserCount")),
            "category": c.get("liveCategoryValue")}


def viewers_of(status: str | None, count) -> int | None:
    """방송 중(OPEN)이 아니면 0. 꺼진 방송에도 지난 값·채팅 대기 인원이 올 수 있어 의미가 없다."""
    if status != "OPEN":
        return 0
    return int(count) if isinstance(count, (int, float)) and not isinstance(count, bool) else None


def parse_channel(resp: dict | None) -> dict[str, Any] | None:
    c = content(resp)
    if not c:
        return None
    return {"name": c.get("channelName"), "image": c.get("channelImageUrl"), "open_live": c.get("openLive")}


def parse_logged_in(resp: dict | None) -> dict[str, Any]:
    c = content(resp)
    if c is None:
        return {"ok": False, "status": (resp or {}).get("status"), "error": (resp or {}).get("error")}
    # 값(사용자 해시·닉네임)은 남기지 않는다. 있는지만 본다.
    return {"ok": True, "logged_in": bool(c.get("loggedIn")), "has_user_hash": bool(c.get("userIdHash"))}


def parse_tier(resp: dict | None) -> dict[str, Any]:
    c = content(resp)
    if c is None:
        return {"status": (resp or {}).get("status"), "tier": None}
    tier = c.get("tierNo")
    return {"status": 200, "tier": tier if isinstance(tier, int) else None}


def multiplier(tier: int | None) -> float:
    return {1: 1.2, 2: 2.0}.get(tier or 0, 1.0)


def has_watch_hour(claims: list[dict]) -> bool:
    return any(c.get("claimType") == WATCH_1_HOUR for c in claims)


def pick_button(buttons: list[dict]) -> dict | None:
    """받기 문구가 있는 채팅 영역 버튼을 먼저, 없으면 클래스로 찾은 채팅 영역 버튼."""
    usable = [b for b in buttons if b.get("visible") and not b.get("disabled")]
    for pred in (lambda b: b["in_aside"] and b["claim_word"],
                 lambda b: b["claim_word"],
                 lambda b: b["in_aside"] and b["by_class"]):
        for b in usable:
            if pred(b):
                return b
    return None


def parse_balances(resp: dict | None) -> dict[str, dict] | None:
    """{channelId: {amount, active, name}}"""
    c = content(resp)
    if c is None:
        return None
    out = {}
    for x in _items(c.get("data") if isinstance(c, dict) else None):
        cid = x.get("channelId") if isinstance(x, dict) else None
        if isinstance(cid, str) and _CHANNEL_HEX.fullmatch(cid):  # 팔로우 목록과 같은 기준(32자리 16진수)
            amt = number(x.get("amount"))
            out[cid] = {"amount": int(amt) if amt is not None else 0,
                        "active": x.get("active"), "name": x.get("channelName")}
    return out


def parse_followings(resp: dict | None) -> list[dict] | None:
    """[{id, name, open, viewers, title}] (followings·followings/live 응답 모두). 시청자 수는 방송 중일 때만(아니면 0)."""
    c = content(resp)
    if c is None:
        return None
    out = []
    for x in (c.get("followingList") if isinstance(c, dict) else None) or []:
        if not isinstance(x, dict) or not x.get("channelId"):
            continue
        ch = x.get("channel") or {}
        live = x.get("liveInfo") or {}
        is_open = bool(ch.get("openLive")) or bool(live.get("liveTitle"))
        out.append({"id": x["channelId"], "name": ch.get("channelName") or "", "open": is_open,
                    "viewers": viewers_of("OPEN" if is_open else "CLOSE", live.get("concurrentUserCount")),
                    "title": live.get("liveTitle")})
    return out

