"""알림(텔레그램 봇, 디스코드 웹훅).

- 비밀값(봇 토큰, 웹훅 주소)은 관리 화면에서 넣고 /data/secrets/notify.json(0600)에만 둔다. 응답·로그에는
  설정 여부만 보인다.
- 즉시 알림: 로그인 필요, 1시간 보상 버튼 깨짐, 재생 복구 실패. 선택: 1시간 보상 수령, 다른 기기(세션) 쪽에 뜬
  1시간 보상(보상마다 한 번). 매일: 일일 요약.
- 같은 종류 알림은 30분 안에 다시 보내지 않는다(일일 요약·시험, 보상마다 한 번만 보내는 "다른 기기에서 받으세요"는 예외).
- NOTIFY_TELEGRAM_API는 시험용(가짜 서버 주소). 평소에는 쓰지 않는다.
- 본문에 채널 이름(스트리머가 정함)이 들어간다. 텔레그램은 parse_mode 없이 그냥 글로, 디스코드는
  allowed_mentions를 비워 @everyone·@here·역할·사용자 멘션이 걸리지 않게 하고, 마크다운 글자를 이스케이프해
  가린 링크·머리글·굵게 등으로 읽히지 않게 보낸다(우리 알림은 마크다운을 쓰지 않는다).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import write_atomic

log = logging.getLogger("notifier")

TELEGRAM_API = os.environ.get("NOTIFY_TELEGRAM_API", "https://api.telegram.org").rstrip("/")
TOKEN = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{20,80}$")
CHAT = re.compile(r"^-?\d{3,20}$|^@[A-Za-z0-9_]{4,40}$")
WEBHOOK = re.compile(r"^https://(discord\.com|discordapp\.com|ptb\.discord\.com|canary\.discord\.com)/api/webhooks/\d+/[A-Za-z0-9_-]+$")
QUIET_SEC = 1800
NO_QUIET = ("daily", "test", "hour_elsewhere")  # hour_elsewhere는 시청기가 claimId로 한 번만 보낸다
DISCORD_MAX = 1900  # 디스코드 content 한도 2000자
DISCORD_SUPPRESS_EMBEDS = 1 << 2  # 메시지 flags: 주소 미리보기(임베드)를 붙이지 않는다(텔레그램 disable_web_page_preview와 같게)
# 디스코드 마크다운으로 읽히는 글자: 굵게·기울임·밑줄·취소선(*_~), 코드(`), 가리기(||), 가린 링크([글](주소)),
# 머리글(#), 인용(>), 멘션·채널·시각·사용자 이모지(<...>), @everyone. 앞에 \를 붙이면 글자 그대로 보인다.
_DISCORD_MD = re.compile(r"([\\*_~`|\[\]<>#@])")


def discord_escape(text: str, limit: int = DISCORD_MAX) -> str:
    """디스코드로 보낼 글을 이스케이프하고 limit자로 자른다. 자른 끝에 짝 없는 \\가 남지 않게 한다."""
    out = _DISCORD_MD.sub(r"\\\1", text)[:limit]
    if (len(out) - len(out.rstrip("\\"))) % 2:
        out = out[:-1]
    return out


_LOCK = threading.Lock()  # notify.json 읽고 고쳐 쓰기(PUT /api/notify는 스레드풀에서 돈다)


class Notifier:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "secrets" / "notify.json"
        self.last: dict[str, float] = {}
        self.history: list[dict] = []   # 최근 보낸 결과(값 없이)

    # ---- 설정 ----

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def public(self) -> dict:
        c = self._load()
        return {"telegram": bool(c.get("telegram_token") and c.get("telegram_chat_id")),
                "telegram_token_set": bool(c.get("telegram_token")), "telegram_chat_set": bool(c.get("telegram_chat_id")),
                "discord": bool(c.get("discord_webhook")), "recent": self.history[-10:]}

    def update(self, telegram_token: str | None = None, telegram_chat_id: str | None = None,
               discord_webhook: str | None = None) -> dict:
        """None은 그대로, 빈 문자열은 지움."""
        with _LOCK:
            return self._update(telegram_token, telegram_chat_id, discord_webhook)

    def _update(self, telegram_token: str | None, telegram_chat_id: str | None, discord_webhook: str | None) -> dict:
        c = self._load()
        for key, val, rx in (("telegram_token", telegram_token, TOKEN), ("telegram_chat_id", telegram_chat_id, CHAT),
                             ("discord_webhook", discord_webhook, WEBHOOK)):
            if val is None:
                continue
            val = val.strip()
            if not val:
                c.pop(key, None)
            elif not rx.match(val):
                raise ValueError({"telegram_token": "텔레그램 봇 토큰 꼴이 아닙니다",
                                  "telegram_chat_id": "텔레그램 chat id 꼴이 아닙니다(숫자 또는 @채널)",
                                  "discord_webhook": "디스코드 웹훅 주소 꼴이 아닙니다"}[key])
            else:
                c[key] = val
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(self.path, json.dumps(c), mode=0o600)  # 고유 임시 파일(0600)에 쓰고 바꿔 넣는다
        log.info("알림 설정 바꿈", extra={"event": "notify_config", "fields": {k: bool(v) for k, v in c.items()}})
        return self.public()

    # ---- 보내기 ----

    def configured(self) -> bool:
        p = self.public()
        return p["telegram"] or p["discord"]

    async def send(self, kind: str, text: str) -> dict:
        now = time.monotonic()
        if kind not in NO_QUIET and now - self.last.get(kind, -1e9) < QUIET_SEC:
            return {"skipped": "quiet"}
        c = self._load()
        if not (c.get("telegram_token") and c.get("telegram_chat_id")) and not c.get("discord_webhook"):
            return {"skipped": "not_configured"}
        self.last[kind] = now
        res = await asyncio.to_thread(self._send_sync, c, text)
        entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind, **res}
        self.history = (self.history + [entry])[-30:]
        lvl = logging.INFO if all(v == "ok" for v in res.values()) else logging.WARNING
        log.log(lvl, f"알림 {kind}", extra={"event": "notify", "fields": entry})
        return res

    @staticmethod
    def _post(url: str, body: dict) -> str:
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "chzzk-log-ssalmuk"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return "ok" if 200 <= r.status < 300 else f"http {r.status}"
        except urllib.error.HTTPError as e:
            return f"http {e.code}"
        except Exception as e:  # 주소·토큰이 든 예외 문장은 남기지 않는다
            return type(e).__name__

    def _send_sync(self, c: dict, text: str) -> dict:
        out = {}
        if c.get("telegram_token") and c.get("telegram_chat_id"):
            # parse_mode를 넣지 않는다(채널 이름이 HTML·Markdown으로 읽히지 않게)
            out["telegram"] = self._post(f"{TELEGRAM_API}/bot{c['telegram_token']}/sendMessage",
                                         {"chat_id": c["telegram_chat_id"], "text": text[:4000],
                                          "disable_web_page_preview": True})
        if c.get("discord_webhook"):
            out["discord"] = self._post(c["discord_webhook"], {"content": discord_escape(text),
                                                               "allowed_mentions": {"parse": []},
                                                               "flags": DISCORD_SUPPRESS_EMBEDS})
        return out
