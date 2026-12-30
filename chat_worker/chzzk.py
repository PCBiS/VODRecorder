"""Anonymous-first, receive-only Chzzk client."""
import asyncio
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from . import __version__
from .archive import Broadcast, KST, obj


class Throttled(Exception):
    pass


class Restricted(Exception):
    pass


def reason(exc):
    """A fixed word for the log. Other texts may quote a response, so only the type is logged for them."""
    if isinstance(exc, Restricted):
        return "restricted"
    text = str(exc)
    known = ("missing room", "unknown live state", "missing broadcast identity", "no content", "response size")
    return text if isinstance(exc, ValueError) and text in known else None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, cookie=None):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    opener.addheaders = [("User-Agent", f"VODRecorder-Chat/{__version__}"), ("Accept", "application/json")]
    if cookie:
        opener.addheaders.append(("Cookie", cookie))
    try:
        with opener.open(url, timeout=8) as response:
            data = response.read(2_000_001)
    except HTTPError as exc:
        exc.close()
        if exc.code in (403, 429):
            raise Throttled from None
        raise
    if len(data) > 2_000_000:
        raise ValueError("response size")
    result = obj(data.decode())
    if not result or result.get("code") in (403, 429):
        raise Throttled
    if result.get("code") == 42601:
        raise Restricted
    if not isinstance(result.get("content"), dict):
        raise ValueError("no content")
    return result["content"]


def cookie_header(cookies):
    return "; ".join(f"{name}={cookies[name]}" for name in ("NID_AUT", "NID_SES"))


async def lookup(channel, previous, cookies=None, *, force_detail=False):
    async def read(url):
        if cookies:
            return await asyncio.to_thread(fetch, url, cookie_header(cookies))
        return await asyncio.to_thread(fetch, url)

    base = "https://api.chzzk.naver.com"
    status = await read(f"{base}/polling/v2/channels/{channel.channel_id}/live-status")
    room = status.get("chatChannelId")
    if room is None and status.get("adult") is True:
        # Without an adult login the answer is code 200 with no room, not code 42601.
        raise Restricted
    if not isinstance(room, str) or not re.fullmatch("[A-Za-z0-9_-]{1,128}", room):
        raise ValueError("missing room")
    state = status.get("status")
    if state not in ("OPEN", "CLOSE"):
        raise ValueError("unknown live state")
    kind = "live" if state == "OPEN" else "off"
    # live-status has no liveId, but its openDate and liveTitle match live-detail.
    # The same room, state and openDate mean the same broadcast, so live-detail is skipped.
    if (not force_detail and previous and previous.room == room and previous.kind == kind
            and isinstance(status.get("openDate"), str) and status["openDate"] == previous.opened):
        title = status.get("liveTitle")
        if kind == "live" and isinstance(title, str) and title != previous.title:
            return replace(previous, title=title)
        return previous
    detail = await read(f"{base}/service/v2/channels/{channel.channel_id}/live-detail")
    session = str(detail.get("liveId"))
    opened = detail.get("openDate")
    if detail.get("status") != state or not session.isdecimal() or not isinstance(opened, str):
        raise ValueError("missing broadcast identity")
    start = datetime.fromisoformat(opened)
    if start.tzinfo is None:
        start = start.replace(tzinfo=KST)
    if kind == "off":
        if previous and previous.kind == "off" and previous.session == session:
            start = previous.start
        else:
            start = datetime.now(UTC)
    return Broadcast(room, session, opened, str(detail.get("liveTitle") or ""), kind, start)


async def token(room):
    url = "https://comm-api.game.naver.com/nng_main/v1/chats/access-token"
    result = await asyncio.to_thread(fetch, f"{url}?channelId={room}&chatType=STREAMING")
    value = result.get("accessToken")
    if not isinstance(value, str) or not value:
        raise ValueError("no access")
    return value


class Penalized(Restricted):
    """This signed-in account was named by a kick or ban notice."""


# Kick, block and penalty notices can name other users in the room.
# End the session only for these notices about this signed-in account:
# 94015 with this account as userId and a BAN (or no) penalty type, 94005 with it in quitUserIdList.
# Block notices (94006) and mute or cancel penalties do not stop reading, so they are only counted.
NOTICES = (94005, 94006, 94015)


def penalized(cmd, payload, uid):
    if not uid:
        return False
    body = obj(payload) if isinstance(payload, str) else payload
    if not isinstance(body, dict):
        return False
    if cmd == 94015:
        return body.get("userId") == uid and body.get("penaltyType", "BAN") == "BAN"
    if cmd == 94005:
        ids = body.get("quitUserIdList")
        return isinstance(ids, list) and uid in ids
    return False


def endpoint(room):
    server = sum(map(ord, room)) % 9 + 1
    return f"wss://kr-ss{server}.chat.naver.com/chat"


async def receive(ws, room, access, ready, save, uid=None, diag=None):
    common = dict(cid=room, svcid="game", ver="2")
    body = dict(accTkn=access, auth="SEND" if uid else "READ", devType=2001, uid=uid)
    await ws.send(json.dumps(dict(common, cmd=100, tid=1, bdy=body)))
    connected = False
    ping_sent = False
    deadline = asyncio.get_running_loop().time() + 10
    while True:
        timeout = 20 if connected else deadline - asyncio.get_running_loop().time()
        try:
            packet = await asyncio.wait_for(ws.recv(), timeout)
        except TimeoutError:
            if not connected or ping_sent:
                raise
            await ws.send(json.dumps(dict(cmd=0, ver="2")))
            ping_sent = True
            continue
        ping_sent = False
        frame = obj(packet)
        if not frame:
            if diag:
                diag.reject(None, "frame_not_object")
            continue
        cmd, payload = frame.get("cmd"), frame.get("bdy")
        if cmd == 0:
            await ws.send(json.dumps(dict(cmd=10000, ver="2")))
        elif cmd == 10100 and not connected:
            sid = (obj(payload) or {}).get("sid")
            if not isinstance(sid, str) or not sid:
                raise ValueError("connect refused")
            connected = True
            if diag:
                diag.event("connected")
            ready()
            await ws.send(json.dumps(dict(common, cmd=5101, tid=2, sid=sid, bdy=dict(recentMessageCount=50))))
        elif connected and cmd in (93101, 93102, 15101):
            recent = cmd == 15101
            if recent and isinstance(payload, dict):
                payload = payload.get("messageList")
            if isinstance(payload, list):
                if diag:
                    diag.batch(cmd, payload, recent)
                for item in payload:
                    save(item, recent)
            elif diag:
                diag.reject(cmd, "payload_not_list")
        elif diag and cmd in (93101, 93102, 15101):
            payload = payload.get("messageList") if cmd == 15101 and isinstance(payload, dict) else payload
            if isinstance(payload, list):
                diag.batch(cmd, payload, cmd == 15101, False)
            else:
                diag.reject(cmd, "before_connected")
        elif cmd in NOTICES:
            if diag:
                diag.count("frame_other_cmd")
                # Known notices keep their own counters even if unknown command slots are full.
                diag.count(f"frame_cmd_{int(cmd)}")
            if penalized(cmd, payload, uid):
                raise Penalized
        elif diag:
            diag.count("frame_other_cmd")
            diag.count_cmd(cmd)


async def access_for(room, cookies):
    try:
        return await token(room), None
    except Restricted:
        if not cookies:
            raise
    base = "https://comm-api.game.naver.com/nng_main/v1"
    header = cookie_header(cookies)
    result = await asyncio.to_thread(fetch, f"{base}/chats/access-token?channelId={room}&chatType=STREAMING", header)
    user = await asyncio.to_thread(fetch, f"{base}/user/getUserStatus", header)
    access, uid = result.get("accessToken"), user.get("userIdHash")
    if not isinstance(access, str) or not access or not isinstance(uid, str) or not uid:
        raise Restricted
    return access, uid
