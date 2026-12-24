"""팔로잉 씨앗(규약 판 2): 녹화기 확장이 녹화기 로그인으로 팔로잉 목록 한 쪽을 받을 때 쓰는 주소와 응답 해석.

시청 핵심(chzzk_log_ssalmuk 0.6.1)의 `chzzk.FOLLOWINGS`·`parse_followings`와 같은 주소·같은 필드다(핵심은 고치지 않는다).
표준 라이브러리만 쓴다. 녹화기 이미지에는 규약 모듈과 이 파일만 들어간다. 응답 본문·쿠키는 돌려주는 값에 넣지 않는다.
"""

from __future__ import annotations

import re
from typing import Any

from . import protocol as P

PATH = "/service/v1/channels/followings"
QUERY = {"page": "0", "size": str(P.FOLLOW_LIST_MAX), "sortType": "FOLLOW"}
RESPONSE_MAX = 2 * P.MiB
_ID = re.compile(r"[0-9a-f]{32}\Z")


def url(api_base: str) -> str:
    """API 기준 주소(녹화기 치지직 플랫폼의 api_base) 뒤에 붙인다."""
    q = "&".join(f"{k}={v}" for k, v in QUERY.items())
    return f"{api_base.rstrip('/')}{PATH}?{q}"


def parse(status: int, payload: Any) -> list[dict] | None:
    """200이고 code 200, content.followingList가 목록이면 [{id, name, open}](앞 505개), 아니면 None.
    채널 ID가 32자 16진수가 아닌 항목은 버린다. 이름은 규약 text()로 80자에서 자른다."""
    if status != 200 or not isinstance(payload, dict) or payload.get("code") not in (200, None):
        return None
    content = payload.get("content")
    rows = content.get("followingList") if isinstance(content, dict) else None
    if not isinstance(rows, list):
        return None
    out, seen = [], set()
    for x in rows:
        if not isinstance(x, dict):
            continue
        cid = x.get("channelId")
        if not isinstance(cid, str) or not _ID.fullmatch(cid) or cid in seen:
            continue
        seen.add(cid)
        ch = x.get("channel") if isinstance(x.get("channel"), dict) else {}
        live = x.get("liveInfo") if isinstance(x.get("liveInfo"), dict) else {}
        name = ch.get("channelName") if isinstance(ch.get("channelName"), str) else ""
        is_open = ch.get("openLive") is True or bool(live.get("liveTitle"))
        out.append({"id": cid, "name": P.text(name, P.FOLLOW_NAME_MAX), "open": is_open})
        if len(out) >= P.FOLLOW_LIST_MAX:
            break
    return out
