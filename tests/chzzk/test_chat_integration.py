import asyncio
import json
import time
from datetime import datetime, timedelta, UTC
from types import SimpleNamespace

import pytest

from chat_worker import catalog, chzzk, protocol
from chat_worker.archive import Archive, Broadcast
from chat_worker.fleet import Fleet, ranked
from live_recorder.core.store import Store
from live_recorder.platforms.chzzk.chat import extension, control
from test_web import Web

A, B, C = ("a"*32, "b"*32, "c"*32)
NAME = "chzzk_chat"


@pytest.fixture
def chat_dirs(tmp_path, monkeypatch):
    queue, root = tmp_path / "chatq", tmp_path / "chat"
    queue.mkdir()
    root.mkdir()
    monkeypatch.setenv("CHAT_WORKER_QUEUE", str(queue))
    monkeypatch.setenv("CHAT_DATA", str(root))
    monkeypatch.delenv("CHAT_DEV_CHANNEL", raising=False)
    monkeypatch.setattr(extension, "available", lambda: True)
    return queue, root


def seed(root):
    now = datetime.now(UTC)
    show = Broadcast("room", "1234", now.isoformat(), "제목", "live", now)
    msg = dict(msgTime=int(now.timestamp()*1000), msg="테스트 메시지", msgTypeCode=1,
               profile=dict(nickname="닉네임", userIdHash="private-id"), extras=dict(anonymousToken="private-extra"))
    archive = Archive(root, protocol.Channel(A, "시험"))
    archive.write(show, msg, False, now)
    db = catalog.connect(root)
    catalog.scan(db, root)
    db.close()
    return next(root.glob("*/*.jsonl")).relative_to(root).as_posix()


@pytest.fixture
def chat_site(chat_dirs, tmp_path, server, tools):
    seed(chat_dirs[1])
    with Web(tmp_path, server, tools, extensions=[NAME]) as w:
        w.login()
        yield w


def test_defaults(monkeypatch):
    monkeypatch.delenv("CHAT_DEV_CHANNEL", raising=False)
    follows = [dict(id=B, open=True, name="follow")]
    assert not control.channels(control.initial(), [], {}, follows)
    monkeypatch.setenv("CHAT_DEV_CHANNEL", A)
    defaults = control.initial()
    assert defaults["channels"] == [dict(id=A, name=A, enabled=True, source="manual")]
    defaults["channels"].append(dict(id=B, name=B, enabled=True, source="follow"))
    recording = SimpleNamespace(channel_id=C, name=C, platform="chzzk")
    rows = control.channels(defaults, [recording], {C: (False, time.time())}, follows)
    assert [r["id"] for r in ranked(rows, {})] == [B, C, A]
    assert [r["id"] for r in ranked(rows, {B: False})] == [C, B, A]
    assert [r["id"] for r in control.channels(defaults, [], {}, follows)] == [A, B]


def test_manual(chat_site, chat_dirs):
    w = chat_site
    cfg = w.client.get("/api/chat/state").json()["settings"]
    cfg["channels"].append(dict(id=B, name="manual", enabled=True, source="manual"))
    url = "/api/chat/settings"
    res = w.call("PUT", url, json=cfg)
    assert res.status_code == 200, res.text
    assert not res.json()["settings"]["channels"][0]["enabled"]
    assert w.call("PUT", url, json=cfg).status_code == 200
    assert protocol.read_config(chat_dirs[0])["channels"][-1]["enabled"]
    assert w.call("PUT", url, json=cfg | dict(limit=101)).status_code == 400
    assert protocol.read_config(chat_dirs[0])["gap"] == 15
    for bad in (4, 601, "5", True):
        assert w.call("PUT", url, json=cfg | dict(gap=bad)).status_code == 400
    assert w.call("PUT", url, json=cfg | dict(gap=5)).json()["settings"]["gap"] == 5
    assert protocol.read_config(chat_dirs[0])["gap"] == 5
    assert w.call("PUT", url, json=cfg).json()["settings"]["gap"] == 5  # an old page without the field keeps it
    assert w.client.put(url, json=cfg).status_code == 403
    assert w.client.get("/api/chat/broadcasts").json()[0]["messages"] == 1



def test_settings_save_recovers_broken_control_once(chat_dirs, tmp_path, server, tools, monkeypatch):
    started = []

    async def run(self):
        started.append(asyncio.current_task())
        await asyncio.Event().wait()

    async def active():
        return [task for task in started if not task.done()]

    monkeypatch.setattr(control.Control, "run", run)
    w = Web(tmp_path, server, tools, extensions=[NAME])
    settings = w.h.cfg.extensions_dir / NAME / "channels.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("{broken")
    with w:
        w.login()
        state = w.client.get("/api/chat/state").json()
        assert state["broken"] is True and not w.on_loop(active)
        url = "/api/chat/settings"
        cfg = state["settings"] | {"gap": 9}
        assert w.call("PUT", url, json=cfg | {"limit": 101}).status_code == 400
        assert not w.on_loop(active)
        result = w.call("PUT", url, json=cfg)
        assert result.status_code == 200 and result.json()["broken"] is False
        assert json.loads(settings.read_text()) == cfg
        assert protocol.read_config(chat_dirs[0])["gap"] == cfg["gap"]
        running, = w.on_loop(active)

        result = w.call("PUT", url, json=cfg)
        assert result.status_code == 200 and result.json()["broken"] is False
        assert w.on_loop(active) == [running] and started == [running]
    assert running.cancelled()


def test_fleet(chat_dirs, monkeypatch):
    async def offline(*args):
        await asyncio.Event().wait()
    monkeypatch.setattr(chzzk, "lookup", offline)
    class Fake:
        def __init__(self, q, root, ch):
            self.archive = SimpleNamespace(channel=ch)
            self.state, self.count, self.last, self.gap, self.show = "connected", 0, None, None, None
        async def run(self):
            await asyncio.Event().wait()
    async def exercise():
        fleet = Fleet(*chat_dirs, Fake)
        rows = [dict(id=cid, name=cid, source="manual", enabled=True) for cid in [A,B]]
        cfg = protocol.validate(dict(version=1, channels=rows, delete=False, limit=1))
        await fleet.reconcile(cfg, "idle")
        # Unknown and not kept: no sockets until a check says live.
        assert not fleet.jobs and sorted(fleet.probes) == [A, B]
        rows[0]["keep"] = True
        await fleet.reconcile(cfg, "idle")
        assert list(fleet.jobs) == [A]
        rows[1]["open"] = True
        await fleet.reconcile(cfg, "idle")
        assert list(fleet.jobs) == [B]
        await fleet.close()
    asyncio.run(exercise())


def test_anonymous_first(monkeypatch):
    seen = []
    def fetch(url, cookie=None):
        seen.append(bool(cookie))
        if not cookie:
            raise chzzk.Restricted
        return {"userIdHash": "synthetic", "accessToken": "fixture"}
    monkeypatch.setattr(chzzk, "fetch", fetch)
    assert asyncio.run(chzzk.access_for("room", {"NID_AUT":"demo", "NID_SES":"demo"}))[1] == "synthetic"
    assert seen == [False, True, True]


def test_mcp_and_permissions(chat_site):
    w = chat_site
    def issue(read, scope="view"):
        data = dict(name="test", scope=scope, chat_read=read)
        key = w.call("POST","/api/keys",json=data).json()["value"]
        return {"Authorization": "Bearer " + key}
    url = "/api/chat/mcp"
    headers = issue(True)
    for scope in ("view", "operate"):
        denied = issue(False, scope)
        assert w.client.get("/api/chat/broadcasts",headers=denied).status_code == 403
        assert w.client.post(url,json={},headers=denied).status_code == 403
    assert w.call("POST",url,json={}).status_code == 403
    for method, path in [("PUT","settings"),("POST","delete"),("GET","download"),("GET","state")]:
        assert w.client.request(method,"/api/chat/"+path,headers=headers).status_code == 403
    path = w.client.get("/api/chat/broadcasts",headers=headers).json()[0]["id"]

    def rpc(method, **params):
        msg = dict(jsonrpc="2.0",id=1,method=method,params=params)
        reply = w.client.post(url,headers=headers,json=msg)
        assert reply.status_code == 200
        assert "private-id" not in reply.text and "private-extra" not in reply.text
        return reply.json()["result"]
    assert "tools" in rpc("initialize")["capabilities"]
    assert len(rpc("tools/list")["tools"]) == 5
    for name, args, expected in [
        ("list_broadcasts",{},path), ("search_chat",{"query":"테스트"},"닉네임"),
        ("get_chat",{"broadcast":path,"user_tags":True},"테스트 메시지"),
        ("top_chatters",{"broadcast":path},"닉네임#"), ("chat_activity",{"broadcast":path},"전체 1건")]:
        result = rpc("tools/call",name=name,arguments=args)
        assert not result["isError"] and expected in result["content"][0]["text"], result
    assert rpc("tools/call",name="get_chat",arguments={"broadcast":"../x"})["isError"]
    assert rpc("tools/call",name="search_chat",arguments={})["isError"]
    w.app.state.key_rates.limits["read"] = 1
    assert w.client.post(url,headers=headers,json={}).status_code == 429


def test_keys_cannot_search_by_user_id(chat_site):
    """사용자 식별값 검색은 로그인한 관리자만 한다. 키로 부르면 403이다."""
    w = chat_site
    extras = ["chat_read", "chat_export"]
    reply = w.call("POST", "/api/keys", json=dict(name="uid", scope="operate", extras=extras)).json()
    assert reply["key"]["chat_read"] is True and reply["key"]["chat_export"] is True
    headers = {"Authorization": "Bearer " + reply["value"]}
    path = w.client.get("/api/chat/broadcasts").json()[0]["id"]

    def search(field, q, **kwargs):
        return w.client.get("/api/chat/messages", params=dict(broadcast=path, field=field, q=q), **kwargs)
    for q in ("private-id", ""):
        denied = search("uid", q, headers=headers)
        assert denied.status_code == 403 and "사용자 ID" in denied.json()["detail"]
    assert search("nickname", "닉네임", headers=headers).json()["total"] == 1
    assert search("uid", "private-id").json()["total"] == 1


def test_forwarded_key_cannot_search_by_user_id():
    """허브가 넘긴 키 신원도 키로 본다."""
    for state, key in [(dict(hub_identity={"auth": "key"}), True), (dict(api_key={"id": "a"}), True),
                       (dict(hub_identity={"auth": "session"}), False), (dict(), False)]:
        assert extension.by_key(SimpleNamespace(state=SimpleNamespace(**state))) is key


def test_mcp_nickname_stays_on_one_line(chat_dirs):
    """닉네임의 줄바꿈으로 결과에 가짜 줄을 끼우지 못한다."""
    from live_recorder.platforms.chzzk.chat import mcp, reader
    root = chat_dirs[1]
    path = seed(root)
    db = catalog.connect(root)
    db.execute("UPDATE messages SET nickname=?", ("가\n나\r\n다\u2028라",))
    db.commit()
    db.close()
    with reader.open_index(root) as db:
        for name, args in [("top_chatters", dict(broadcast=path)), ("get_chat", dict(broadcast=path)),
                           ("search_chat", dict(query="테스트"))]:
            values = mcp.TOOLS[name][0].model_validate(args).model_dump(by_alias=True)
            assert "가 나 다 라" in mcp.run(db, name, values), name


def test_openapi_tells_the_two_chat_permissions_apart(chat_site):
    paths = chat_site.client.get("/api/openapi.json").json()["paths"]
    for path, ops in paths.items():
        if path.startswith("/api/chat/"):
            for op in ops.values():
                export = path in ("/api/chat/exports", "/api/chat/exports/{ident}")
                assert (op.get("x-chat-export"), op.get("x-chat-read")) == ((True, None) if export else (None, True)), path
                assert ("chat_export" in op["description"]) is export


def test_recorder_login_rotation(chat_dirs, tmp_path, monkeypatch):
    from live_recorder.platforms import credentials

    queue, root = chat_dirs
    cfg = SimpleNamespace(data_dir=tmp_path)
    settings_dir = tmp_path / "settings"
    settings_dir.mkdir()
    ctx = SimpleNamespace(cfg=cfg, data_dir=settings_dir, store=SimpleNamespace(list_channels=lambda: []),
                          live_states=lambda _: {})
    manager = control.Control(ctx)
    manager.load()
    async def follows(ctx, values):
        return [dict(id=B, name="following", open=True)]
    monkeypatch.setattr(control, "following", follows)

    async def exercise():
        fleet = Fleet(queue, root, None)
        await fleet.reconcile(None, "idle")
        for i in (1, 2):
            values = {name: f"fake-credential-{i}-{name}" for name in credentials.names("chzzk")}
            credentials.save(cfg, "chzzk", values)
            await manager.sync()
            await asyncio.sleep(0)
            await fleet.reconcile(protocol.read_config(queue), "idle")
            assert fleet.cookies == credentials.load(cfg, "chzzk")
            assert not (queue / "cookie.inbox").exists()
            await manager.sync()
            assert manager.follows and not manager.rows
            assert all(b"fake-credential" not in f.read_bytes() for f in queue.iterdir())
        credentials.clear(cfg, "chzzk")
        await manager.sync()
        await fleet.reconcile(protocol.read_config(queue), "idle")
        assert fleet.cookies is None and not manager.follows
    asyncio.run(exercise())


def test_broken_cookie_file_keeps_sync_alive(chat_dirs, tmp_path):
    from live_recorder.platforms import credentials

    queue, _ = chat_dirs
    cfg = SimpleNamespace(data_dir=tmp_path)
    settings_dir = tmp_path / "settings"
    settings_dir.mkdir()
    sent = []
    ctx = SimpleNamespace(cfg=cfg, data_dir=settings_dir, store=SimpleNamespace(list_channels=lambda: []),
                          live_states=lambda _: {}, notify=lambda *a, **k: sent.append(k["key"]) or "queued")
    manager = control.Control(ctx)
    manager.load()
    credentials.save(cfg, "chzzk", {name: "fake" for name in credentials.names("chzzk")})
    credentials.path(cfg, "chzzk").write_text("{broken")
    (queue / "config.json").unlink(missing_ok=True)
    manager.config, manager.started = None, 0
    asyncio.run(manager.sync())
    assert protocol.read_config(queue)["generation"] == manager.generation
    assert sent == ["offline"]  # 작업기 응답 없음 알림도 막히지 않는다


def test_no_login_when_anonymous_works(monkeypatch):
    calls = []
    def fetch(url, cookie=None):
        calls.append(cookie)
        return dict(accessToken="demo")
    monkeypatch.setattr(chzzk, "fetch", fetch)
    assert asyncio.run(chzzk.access_for("room", {"NID_AUT":"demo","NID_SES":"demo"})) == ("demo",None)
    assert calls == [None]


def test_dev_default_persists_opt_out(chat_dirs, tmp_path, monkeypatch):
    monkeypatch.setenv("CHAT_DEV_CHANNEL", A)
    monkeypatch.setenv("CHAT_DEV_NAME", "test channel")
    ctx = SimpleNamespace(data_dir=tmp_path, store=SimpleNamespace(list_channels=lambda: []), live_states=lambda _: {})
    manager = control.Control(ctx)
    manager.load()
    manager.refresh()
    assert manager.rows[0]["enabled"]
    disabled = manager.settings.copy()
    disabled["channels"] = [dict(manager.rows[0], enabled=False)]
    manager.refresh(disabled)
    manager = control.Control(ctx)
    manager.load()
    manager.refresh()
    assert not manager.rows[0]["enabled"]


def test_protect_writable_archive(chat_site, chat_dirs):
    w = chat_site
    path = w.client.get("/api/chat/broadcasts").json()[0]["id"]
    assert w.call("POST","/api/chat/delete",json=dict(broadcast=path)).status_code == 403
    cfg = w.client.get("/api/chat/state").json()["settings"]
    assert w.call("PUT","/api/chat/settings",json=cfg | dict(delete=True)).status_code == 200
    assert w.call("POST","/api/chat/delete",json=dict(broadcast=path)).status_code == 409
    assert w.client.get("/api/chat/download",params=dict(broadcast="../secret_live.jsonl")).status_code == 400
    assert w.client.get("/api/chat/download",params=dict(broadcast=path)).status_code == 200
    assert not (chat_dirs[0] / "delete.json").exists()


def test_waiting_becomes_live(chat_dirs, monkeypatch):
    class Fake:
        def __init__(self, queue, root, channel):
            self.archive = SimpleNamespace(channel=channel)
            self.state = "connected"
            self.last = self.gap = self.show = None
            self.count = 0

        async def run(self):
            await asyncio.Event().wait()

    async def lookup(channel, previous):
        return SimpleNamespace(kind="live" if channel.channel_id == B else "off")

    async def exercise():
        fleet = Fleet(*chat_dirs, Fake)
        cfg = dict(limit=1, channels=[dict(id=x, name=x, enabled=True, source="manual") for x in (A,B)])
        await fleet.reconcile(cfg, "idle")
        await asyncio.gather(*fleet.probes.values())
        await fleet.reconcile(cfg, "idle")
        assert list(fleet.jobs) == [B]
        status = json.loads((chat_dirs[0] / "status.json").read_text())
        assert status["idle"] == [A] and status["waiting"] == []
        await fleet.close()

    monkeypatch.setattr(chzzk, "lookup", lookup)
    asyncio.run(exercise())


def test_view_only_has_no_chat(chat_dirs, tmp_path, server, tools):
    site = Web(tmp_path, server, tools, extensions=[NAME])
    site.h.cfg.account_path.unlink()
    with site as w:
        for rule in extension.EXTENSION.access_rules:
            response = w.client.request(rule.method, rule.path, json={})
            assert response.status_code == 403


def test_sealed_delete(chat_site, chat_dirs):
    import gzip
    w = chat_site
    queue, root = chat_dirs
    path = next(root.glob("*/*.jsonl"))
    packed = path.with_suffix(".jsonl.gz")
    packed.write_bytes(gzip.compress(path.read_bytes()))
    path.unlink()
    cfg = w.client.get("/api/chat/state").json()["settings"]
    assert w.call("PUT","/api/chat/settings",json=cfg | dict(delete=True)).status_code == 200
    fleet = Fleet(queue, root, None)
    settings = protocol.read_config(queue)
    settings["channels"] = []
    asyncio.run(fleet.reconcile(settings, "idle"))
    name = path.relative_to(root).as_posix()
    assert w.call("POST","/api/chat/delete",json={"broadcast":name}).status_code == 200
    assert packed.exists()
    asyncio.run(fleet.reconcile(settings, "idle"))
    assert not packed.exists()


def test_chat_grant_on_existing_key(chat_site):
    w = chat_site
    result = w.call("POST", "/api/keys", json={"name": "existing", "scope": "view"}).json()
    path = "/api/keys/" + result["key"]["id"]
    headers = {"Authorization": "Bearer " + result["value"]}
    def read():
        return w.client.get("/api/chat/broadcasts", headers=headers).status_code
    assert read() == 403
    assert w.client.put(path, headers=headers, json={"chat_read": True}).status_code == 403
    assert w.call("PUT", path, json={"chat_read": "false"}).status_code in (400, 422)
    assert read() == 403
    for enabled, status in [(True, 200), (False, 403)]:
        assert w.call("PUT", path, json={"chat_read": enabled}).status_code == 200
        assert read() == status
        assert w.client.get("/api/channels", headers=headers).status_code == 200

    def exports():
        return w.client.get("/api/chat/exports", headers=headers).status_code
    for extras, want in [(["chat_export"], (403, 200)), (["chat_read"], (200, 403)), (["chat_read", "chat_export"], (200, 200))]:
        assert w.call("PUT", path, json={"extras": extras}).status_code == 200
        assert (read(), exports()) == want
    assert w.call("PUT", path, json={"chat_read": False}).status_code == 200  # 옛 방식은 내보내기를 그대로 둔다
    assert (read(), exports()) == (403, 200)


def test_broadcast_list_follows_timeline(chat_dirs):
    """방송 밖 파일도 그 세션의 방송 시작 시각(opened)을 함께 가진다. 목록은 파일마다 수집을 시작한 시각으로 최신순이어서
    방송이 끝난 뒤의 방송 밖 기록이 그 방송 중 기록보다 위에 온다(옛 정렬은 같은 opened 안에서 방송 중을 먼저 두었다)."""
    from live_recorder.platforms.chzzk.chat import reader
    _, root = chat_dirs
    archive = Archive(root, protocol.Channel(A, "시험"))
    base = datetime.now(UTC).replace(microsecond=0) - timedelta(days=2)
    first, second = base.isoformat(), (base + timedelta(days=1)).isoformat()
    shows = [("1", first, "live", base), ("1", first, "off", base + timedelta(hours=4)),
             ("1", first, "off", base + timedelta(hours=9)), ("2", second, "live", base + timedelta(days=1)),
             ("2", second, "off", base + timedelta(days=1, hours=5))]
    for n, (session, opened, kind, start) in enumerate(shows):
        msg = dict(msgTime=int((start + timedelta(minutes=1)).timestamp()*1000), msg=f"메시지{n}", msgTypeCode=1,
                   profile=dict(nickname=f"닉{n}", userIdHash=f"id{n}"))
        assert archive.write(Broadcast("room", session, opened, "제목", kind, start), msg, False, start + timedelta(minutes=1))
    db = catalog.connect(root)
    catalog.scan(db, root)
    db.close()
    day = lambda t: t.astimezone(reader.KST).date().isoformat()
    with reader.open_index(root) as db:
        items = reader.broadcasts(db, {"from": day(base - timedelta(days=1)), "to": day(base + timedelta(days=2))})
    got = [(r["session_id"], r["kind"], r["started"]) for r in items]
    want = [(s, k, t.timestamp()) for s, _, k, t in reversed(shows)]
    assert got == want
    # 방송 밖도 방송 시작 시각은 그대로 남는다(MCP 목록이 함께 보여 준다)
    assert {r["opened"] for r in items if r["session_id"] == "1"} == {base.timestamp()}


def test_broadcast_list_same_start_puts_later_chat_first(chat_dirs):
    """이름의 시작 시각이 같은 방송 중·방송 밖 파일은 마지막 채팅이 늦은 쪽이 위다(옛 정렬은 종류 순으로 방송 중을 먼저 두었다)."""
    from live_recorder.platforms.chzzk.chat import reader
    _, root = chat_dirs
    archive = Archive(root, protocol.Channel(A, "시험"))
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
    for kind, after in (("live", 1), ("off", 30)):
        msg = dict(msgTime=int((start + timedelta(minutes=after)).timestamp()*1000), msg=kind, msgTypeCode=1,
                   profile=dict(nickname="닉", userIdHash="id"))
        assert archive.write(Broadcast("room", "1", start.isoformat(), "제목", kind, start), msg, False, start + timedelta(minutes=after))
    db = catalog.connect(root)
    catalog.scan(db, root)
    db.close()
    day = start.astimezone(reader.KST).date().isoformat()
    with reader.open_index(root) as db:
        items = reader.broadcasts(db, {"from": day, "to": day})
    assert [r["kind"] for r in items] == ["off", "live"] and items[0]["started"] == items[1]["started"]


def test_chat_recordings_only_given_platform(tmp_path):
    """ 채팅의 녹화 여부는 준 플랫폼의 세션만 본다. 다른 플랫폼의 같은 방송 번호는 섞이지 않는다."""
    store = Store(tmp_path / "state.db", tmp_path)
    try:
        for platform, live_id in (("chzzk", "1"), ("youtube", "1"), ("youtube", "2"), ("chzzk", "3")):
            store.create_session(channel_id=platform, platform=platform, live_id=live_id)
        ids = ["1", "2", "3", "4"]
        assert store.chat_recordings("chzzk", ids) == {"1", "3"}
        assert store.chat_recordings("youtube", ids) == {"1", "2"}
    finally:
        store.close()


def test_messages_browser_look_color_and_no_uid(chat_dirs):
    from chat_worker import badges, emoji
    from live_recorder.platforms.chzzk.chat import reader

    _, root = chat_dirs
    now = datetime.now(UTC)
    show = Broadcast("room", "200", now.isoformat(), "제목", "live", now)
    front_ok = "https://ssl.pstatic.net/static/nng/glive/icon/ready.png"
    front_wait = "https://ssl.pstatic.net/static/nng/glive/icon/wait.png"
    emo_url = "https://ssl.pstatic.net/static/nng/glive/emoji/emo.png"
    chan_url = "https://ssl.pstatic.net/static/nng/glive/badge/medal_200.png"
    mark_url = badges.mark_url("CHALLENGER")
    uid = "viewer-uid-hash"

    archive = Archive(root, protocol.Channel(A, "시험"))
    msg = dict(
        msgTime=int(now.timestamp() * 1000),
        msg="안녕 {:emo:}",
        msgTypeCode=1,
        profile=dict(
            nickname="시청자",
            userIdHash=uid,
            verifiedMarkType="CHALLENGER",
            activityBadges=[
                dict(imageUrl=front_ok, activated=True),
                dict(imageUrl=front_wait, activated=True),
            ],
            streamingProperty=dict(activatedAchievementBadgeIds=["medal_200"]),
        ),
        extras=dict(emojis={"emo": emo_url}),
    )
    assert archive.write(show, msg, False, now)
    db = catalog.connect(root)
    try:
        assert catalog.scan(db, root) == 0
        front_ok_key = emoji.key_for(front_ok)
        front_wait_key = emoji.key_for(front_wait)
        mark_key = emoji.key_for(mark_url)
        chan_key = emoji.key_for(chan_url)
        emo_key = emoji.key_for(emo_url)
        with db:
            db.execute("INSERT OR IGNORE INTO emojis(key,url) VALUES(?,?)", (chan_key, chan_url))
            db.execute("UPDATE channel_badges SET key=? WHERE id=?", (chan_key, "medal_200"))
            db.execute(
                "UPDATE emojis SET mime='image/png' WHERE key IN (?,?,?,?)",
                (front_ok_key, mark_key, chan_key, emo_key),
            )
            db.execute("UPDATE emojis SET mime=NULL WHERE key=?", (front_wait_key,))
    finally:
        db.close()

    path = next(root.glob("*/*.jsonl")).relative_to(root).as_posix()
    expected = 0
    for ch in uid:
        expected = (expected * 31 + ord(ch)) & 0xFFFFFFFF
    expected %= 12
    assert reader.nick_color(uid) == expected
    assert reader.nick_color(None) == 0
    assert reader.nick_color("") == 0

    with reader.open_index(root) as ro:
        result = reader.messages(ro, {}, [path], 0, 50, browser=True)
        assert result["total"] == 1
        row = result["rows"][0]
        assert "uid" not in row
        assert row["color"] == expected and 0 <= row["color"] < 12
        assert row["icons"] == {"emo": emo_key}
        assert row["look"] == dict(badges=[front_ok_key], marks=[mark_key, chan_key])

        mcp_result = reader.messages(ro, {}, [path], 0, 50, browser=False)
        mcp_row = mcp_result["rows"][0]
        assert mcp_row["uid"] == uid
        assert "color" not in mcp_row and "look" not in mcp_row and "icons" not in mcp_row


def test_messages_browser_legacy_db_without_badge_tables(tmp_path):
    import sqlite3
    from live_recorder.platforms.chzzk.chat import reader

    db_dir = tmp_path / ".chat-index"
    db_dir.mkdir(mode=0o700)
    db_path = db_dir / "search.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE files(
             path TEXT PRIMARY KEY, generation TEXT, size INTEGER, mtime INTEGER, offset INTEGER,
             channel TEXT, session TEXT, opened REAL, last_record REAL, valid INTEGER,
             sha256 TEXT, raw_size INTEGER);
            CREATE TABLE messages(
             path TEXT, offset INTEGER, channel TEXT, session TEXT, kind TEXT, at TEXT,
             event TEXT, nickname TEXT, uid TEXT, message TEXT,
             PRIMARY KEY(path,offset)) WITHOUT ROWID;
            CREATE TABLE details(path TEXT PRIMARY KEY, title TEXT);
            CREATE TABLE icons(path TEXT, offset INTEGER, icons TEXT, PRIMARY KEY(path,offset)) WITHOUT ROWID;
            CREATE TABLE emojis(key TEXT PRIMARY KEY, url TEXT, mime TEXT, retry REAL DEFAULT 0);
            """
        )
        conn.execute(
            "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("ch/f_live.jsonl", 0, A, "1", "live", "2026-06-15T00:00:00.000Z", "chat", "옛유저", "old-uid", "안녕"),
        )
        conn.commit()
    finally:
        conn.close()

    with reader.open_index(tmp_path) as ro:
        result = reader.messages(ro, {}, ["ch/f_live.jsonl"], 0, 50, browser=True)
    row = result["rows"][0]
    assert "uid" not in row
    assert row["color"] == reader.nick_color("old-uid")
    assert row["icons"] == {}
    assert row["look"] == dict(badges=[], marks=[])


def test_messages_browser_batches_over_500_badge_keys(tmp_path):
    import sqlite3
    from live_recorder.platforms.chzzk.chat import reader

    db_dir = tmp_path / ".chat-index"
    db_dir.mkdir(mode=0o700)
    db_path = db_dir / "search.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(catalog.SCHEMA)
        all_keys = [f"{i:032x}" for i in range(1, 541)]
        conn.executemany("INSERT INTO emojis(key,url,mime) VALUES(?,?,?)",
                         [(k, f"https://ssl.pstatic.net/{k}.png", "image/png") for k in all_keys])
        for row_idx in range(60):
            chunk = all_keys[row_idx * 9:(row_idx + 1) * 9]
            offset = row_idx * 100
            conn.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("ch/b_live.jsonl", offset, A, "1", "live",
                 f"2026-06-15T00:00:{row_idx:02d}.000Z", "chat", "유저", f"u{row_idx}", "msg"),
            )
            if chunk:
                conn.execute("INSERT INTO badges VALUES(?,?,?)",
                             ("ch/b_live.jsonl", offset, json.dumps(dict(front=chunk))))
        conn.commit()
    finally:
        conn.close()

    with reader.open_index(tmp_path) as ro:
        result = reader.messages(ro, {}, ["ch/b_live.jsonl"], 0, 100, browser=True)
    assert result["total"] == 60
    assert result["rows"][0]["look"]["badges"] == [f"{i:032x}" for i in range(1, 10)]
    assert result["rows"][59]["look"]["badges"] == [f"{i:032x}" for i in range(532, 541)]


def test_chat_image_endpoint_serves_valid_types_and_rejects_bad_requests(chat_site, chat_dirs, tmp_path):
    w = chat_site
    files = chat_dirs[1] / ".chzzk-emoji" / "files"
    files.mkdir(parents=True, mode=0o700, exist_ok=True)
    samples = [
        ("1" * 32, b"\x89PNG\r\n\x1a\npng-data", "image/png"),
        ("2" * 32, b"GIF89a-gif-data", "image/gif"),
        ("3" * 32, b"\xff\xd8\xff\xe0jpeg-data", "image/jpeg"),
        ("4" * 32, b"RIFF\x10\x00\x00\x00WEBPvp8 ", "image/webp"),
    ]
    for key, body, content_type in samples:
        (files / key).write_bytes(body)
        resp = w.client.get(f"/api/chat/image/{key}")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == content_type
        assert resp.content == body

    outside = tmp_path / "outside.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\noutside")
    (files / ("5" * 32)).symlink_to(outside)
    (files / ("6" * 32)).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * (2 * 1024**2))
    (files / ("7" * 32)).write_bytes(b"<html>not-an-image")

    for bad_key in ("A" * 32, "short", "f" * 32, "5" * 32, "6" * 32, "7" * 32):
        assert w.client.get(f"/api/chat/image/{bad_key}").status_code == 404, bad_key

    w.client.cookies.clear()
    assert w.client.get(f"/api/chat/image/{'1' * 32}").status_code in (401, 403)
