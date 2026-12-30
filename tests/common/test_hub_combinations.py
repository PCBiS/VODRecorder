"""플랫폼 셋의 켜짐 조합 여덟 가지와 끄기 대기 하나: 닫힌 플랫폼의 자료는 화면·API·문서·묶음 어디에도 없다
.

실제 소켓의 허브(실제 `Forwarder`)와 서명 관문(`HubGate`)을 쓰는 흉내 플랫폼 셋을 한 번 띄우고, 선택과 보고만 바꿔 가며
본다. 흉내 플랫폼은 어떤 GET에도 자기 표식이 든 200을 답하고, 받은 요청을 모두 적는다. 조합마다 플랫폼이 받은 요청을
기대한 목록과 통째로 견주므로 닫힌 플랫폼에 새어 간 요청이 하나라도 있으면 드러난다.
"""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import secrets
import time
import zipfile
from types import SimpleNamespace

from live_recorder.core import link
from live_recorder.hub import statelink
from live_recorder.hub.peers import Peer
from live_recorder.web.hubgate import IDENTITY_KEY
from test_hub_docs import NAMES, PLATFORMS, arrange, section
from test_hub_forward import Hub, Platform
from test_hub_logs import EXPORT, export_logs
from test_hub_statelink import make_report, signed

# (켜기로 고른 것, 끄기를 골랐지만 아직 일하는 것). 부분집합 여덟 가지와 끄기 대기 하나
COMBINATIONS = [(on, ()) for size in range(len(PLATFORMS) + 1) for on in itertools.combinations(PLATFORMS, size)]
COMBINATIONS.append((("chzzk",), ("youtube",)))
PAGES = ("/", "/api/channels", "/static/app.js")          # 화면 문서, API, 정적 파일
NOTICE = "/api/platforms"                                  # 로그인한 세션만 닫힌 플랫폼에서도 받는 고지 글


def mark(platform):
    return f"표식-{platform}"


class Marked(Platform):
    """어떤 GET에도 자기 표식을, 로그 내려받기에는 표식이 든 ZIP을 답한다."""

    def __init__(self, name):
        super().__init__(name, secrets.token_urlsafe(36))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("mark.txt", mark(name))
        self.zip = out.getvalue()

    async def asgi(self, scope, receive, send):
        await receive()
        identity = scope["state"][IDENTITY_KEY]
        self.seen.append({"method": scope["method"], "path": scope["path"], "identity": identity})
        if scope["method"] == "POST" and scope["path"] == EXPORT:
            return await self._reply(send, 200, [("Content-Type", "application/zip")], self.zip)
        if scope["method"] != "GET":
            return await self._reply(send, 405, [])
        charge = [(link.HEADER_CHARGE, "read")] if identity["auth"] == "key" else []
        data = mark(self.name).encode()
        await self._reply(send, 200, [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data))), *charge],
                          data)

    def received(self, since):
        """since번째 뒤에 받은 요청: (방식, 경로, 신원의 종류, 키의 권한과 덧붙은 권한). 신원의 접두가 자기 것인지도 본다."""
        rows = self.seen[since:]
        assert all(row["identity"]["prefix"] == f"/p/{self.name}" for row in rows), rows
        return [(row["method"], row["path"], row["identity"]["auth"],
                 "+".join([row["identity"].get("key_scope", ""), *row["identity"].get("key_extras", [])])) for row in rows]


class Reports:
    """`arrange`가 쓰는 자리: 허브에 실제 서명 보고를 보낸다. 순번은 조합을 바꿔도 계속 오른다."""

    def __init__(self, hub):
        self.hub, self.store = hub, hub.store
        self.seq = itertools.count(1)

    def report(self, _client, platform, **over):
        report = make_report(platform, features=["state", link.FORWARD], key_extras=["chat_read"], seq=next(self.seq), **over)
        headers, body = signed(self.hub.peers[platform], report, now=int(time.time()))
        reply = self.hub.request("POST", statelink.STATE_PATH, [*headers.items(), ("Content-Type", "application/json")], body,
                                 auth="none")
        return SimpleNamespace(status_code=reply.status)

    def switch(self, on, pending_off):
        for platform in PLATFORMS:
            current = self.store.selection(platform)
            if platform not in on and current is not None and current.selected:
                self.store.choose(platform, False)
        arrange(self, None, on=on, pending_off=pending_off)


@contextlib.contextmanager
def running(tmp_path, monkeypatch, *, account):
    for name in ("LIVE_RECORDER_ADMIN_USER", "LIVE_RECORDER_ADMIN_PASSWORD", "LIVE_RECORDER_PROXY_SECRET",
                 "LIVE_RECORDER_ALLOWED_WEB_HOSTS", "LIVE_RECORDER_API_KEYS"):
        monkeypatch.delenv(name, raising=False)
    platforms = {name: Marked(name) for name in PLATFORMS}
    try:
        for platform in platforms.values():
            platform.serve.start()
        peers = {name: Peer(name, "http", "127.0.0.1", p.port, link.Secret.from_text(p.secret))
                 for name, p in platforms.items()}
        hub = Hub(tmp_path, peers, account=account).start()
        try:
            yield hub, platforms, Reports(hub)
        finally:
            hub.stop()
    finally:
        for platform in platforms.values():
            platform.serve.stop()


def listed_open(hub, **kw):
    return {row["id"]: row["open"] for row in hub.get("/api/platforms", **kw).json()["platforms"]}


def assert_closed(reply, platform, where):
    assert reply.status == 409 and mark(platform).encode() not in reply.body, (where, reply.status, reply.body)
    got = reply.json()
    assert got["code"] == "platform_off" and got["state"] == "off", (where, got)


def assert_passed(reply, platform, where):
    assert reply.status == 200 and reply.body == mark(platform).encode(), (where, reply.status, reply.body)


def check_session(hub, platform, is_open, where):
    base = f"/p/{platform}"
    for inner in PAGES:
        reply = hub.get(base + inner)
        if is_open:
            assert_passed(reply, platform, (where, inner))
        elif inner == "/":
            assert reply.status == 409 and reply.one("content-type").startswith("text/html"), (where, reply.status)
            assert "전역설정 > 플랫폼에서 다시 켤 수 있습니다." in reply.body.decode() and mark(platform) not in reply.body.decode()
        else:
            assert_closed(reply, platform, (where, inner))
    assert_passed(hub.get(base + NOTICE), platform, (where, NOTICE))            # 고지 글은 꺼져 있어도 받는다
    if not is_open:                                                            # 예외는 정확히 그 GET 하나다
        for inner in (NOTICE + "?x=1", NOTICE + "/"):
            assert_closed(hub.get(base + inner), platform, (where, inner))
        assert_closed(hub.request("POST", base + NOTICE), platform, (where, "POST " + NOTICE))


def check_documents(hub, opened, where):
    doc = hub.get("/api/openapi.json").json()
    part = section(hub.get("/api/guide").body.decode())
    assert [row["id"] for row in doc["x-platforms"]] == [p for p in PLATFORMS if p in opened], (where, doc["x-platforms"])
    for platform in PLATFORMS:
        for text in (json.dumps(doc, ensure_ascii=False), part):
            for word in (NAMES[platform], f"/p/{platform}"):
                assert (word in text) is (platform in opened), (where, platform, word)


def check_bundle(hub, opened, where):
    reply = export_logs(hub)
    assert reply.status == 200, (where, reply.body)
    with zipfile.ZipFile(io.BytesIO(reply.body)) as archive:
        inside = [name for name in archive.namelist() if name.startswith("platforms/")]
        assert inside == [f"platforms/{p}.zip" for p in sorted(opened)], (where, inside)
        for platform in opened:
            with zipfile.ZipFile(io.BytesIO(archive.read(f"platforms/{platform}.zip"))) as child:
                assert child.read("mark.txt").decode() == mark(platform), where
        sources = json.loads(archive.read("manifest.json"))["sources"]
    assert sources == [{"platform": p, "status": "included", "file": f"platforms/{p}.zip"} if p in opened
                       else {"platform": p, "status": "off", "reason": "off"} for p in sorted(PLATFORMS)], (where, sources)


# 보기 키로는 화면 문서 주소도 본다: 닫혔을 때 키에는 안내 HTML이 아니라 오류 JSON이 간다
KEY_PATHS = {"view": ("/api/channels", "/"), "operate": ("/api/channels",), "chat": ("/api/chat/broadcasts",),
             "archive": ("/api/channels",)}


def check_keys(hub, keys, platform, is_open, where):
    for label, value in keys.items():
        for inner in KEY_PATHS[label]:
            reply = hub.get(f"/p/{platform}{inner}", auth=("key", value))
            spot = (where, label, inner)
            if label == "archive":
                assert reply.status == 403 and reply.json()["code"] == "forbidden", (spot, reply.status, reply.body)
                assert mark(platform).encode() not in reply.body, spot
            elif is_open:
                assert_passed(reply, platform, spot)
            else:
                assert_closed(reply, platform, spot)


def expected_requests(is_open):
    notice = ("GET", NOTICE, "session", "")
    if not is_open:
        return [notice]
    return [*(("GET", inner, "session", "") for inner in PAGES), notice, ("POST", EXPORT, "session", ""),
            ("GET", "/api/channels", "key", "view"), ("GET", "/", "key", "view"), ("GET", "/api/channels", "key", "operate"),
            ("GET", "/api/chat/broadcasts", "key", "view+chat_read")]


def test_session_keys_documents_and_bundle_follow_every_combination(tmp_path, monkeypatch):
    with running(tmp_path, monkeypatch, account=True) as (hub, platforms, reports):
        hub.login()
        reports.switch((), ())                                                        # 채팅 읽기 권한을 선언하는 첫 보고
        keys = {"view": hub.make_key("view")[0], "operate": hub.make_key("operate")[0]}
        keys["chat"], chat_row = hub.make_key("view", chat_read=True)
        keys["archive"] = hub.make_key("archive")[0]
        assert chat_row["chat_read"] is True
        for on, pending_off in COMBINATIONS:
            where = f"켬={on} 끄기 대기={pending_off}"
            opened = {*on, *pending_off}
            reports.switch(on, pending_off)
            before = {name: len(p.seen) for name, p in platforms.items()}
            rows = hub.get("/api/platforms").json()["platforms"]
            assert {row["id"]: row["open"] for row in rows} == {p: p in opened for p in PLATFORMS}, (where, rows)
            for row in rows:
                if row["id"] in pending_off:                                          # 정말 적용 대기인 경우를 본다
                    assert row["selected"] is False and row["pending"] is True and row["running"] is True, row
            for platform in PLATFORMS:
                check_session(hub, platform, platform in opened, where)
            check_documents(hub, opened, where)
            check_bundle(hub, opened, where)
            for platform in PLATFORMS:
                check_keys(hub, keys, platform, platform in opened, where)
            for name, platform in platforms.items():
                assert platform.received(before[name]) == expected_requests(name in opened), (where, name)


# 계정이 없는 화면에서 허브가 열지 않는 것: 문서·로그·설정·파일·접근 키·묶음·켜고 끄기
HUB_ONLY = [("GET", "/api/openapi.json"), ("GET", "/api/guide"), ("GET", "/api/logs"), ("POST", EXPORT),
            ("GET", "/api/settings"), ("PATCH", "/api/settings"), ("GET", "/api/about"), ("GET", "/api/files/roots"),
            ("GET", "/api/files/list"), ("GET", "/api/keys"),
            *(("POST", f"/api/platforms/{p}/{action}") for p in PLATFORMS for action in ("enable", "disable"))]


def test_view_only_follows_every_combination(tmp_path, monkeypatch):
    with running(tmp_path, monkeypatch, account=False) as (hub, platforms, reports):
        for on, pending_off in COMBINATIONS:
            where = f"켬={on} 끄기 대기={pending_off}"
            opened = {*on, *pending_off}
            reports.switch(on, pending_off)
            before = {name: len(p.seen) for name, p in platforms.items()}
            chosen = {p: hub.store.selection(p) for p in PLATFORMS}
            assert listed_open(hub, auth="none") == {p: p in opened for p in PLATFORMS}, where
            for platform in PLATFORMS:
                base = f"/p/{platform}"
                for inner in (*PAGES, NOTICE):
                    reply = hub.get(base + inner, auth="none")
                    if platform in opened:
                        assert_passed(reply, platform, (where, inner))
                    elif inner == "/":
                        assert reply.status == 409 and mark(platform) not in reply.body.decode(), (where, reply.status)
                    else:
                        assert_closed(reply, platform, (where, inner))
                changed = hub.request("POST", base + "/api/channels", [("Origin", hub.url)], auth="none")
                assert changed.status == 403 and changed.json()["view_only"] is True, (where, changed.body)
            for method, path in HUB_ONLY:
                reply = hub.request(method, path, [("Origin", hub.url)], auth="none")
                assert reply.status == 403 and reply.json()["view_only"] is True, (where, method, path, reply.status, reply.body)
            assert {p: hub.store.selection(p) for p in PLATFORMS} == chosen, where      # 켜고 끄기는 바꾸지 못했다
            for name, platform in platforms.items():
                want = [("GET", inner, "view", "") for inner in (*PAGES, NOTICE)] if name in opened else []
                assert platform.received(before[name]) == want, (where, name)
