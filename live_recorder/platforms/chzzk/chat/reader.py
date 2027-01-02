"""Read-only queries for the browser and MCP. KST dates, UTC message timestamps."""
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
EVENTS = ("chat", "donation", "subscription", "system")
# 작업기가 파일을 열 때 이름 앞에 붙이는 수집 시작 시각(chat_worker/archive.py write)
STAMP = re.compile(r"(\d{6}_\d\dh\d\dm\d\ds)_")
HEX_KEY = re.compile(r"[a-f0-9]{32}")
FRONT_MAX = 9


def nick_color(uid):
    n = 0
    for c in str(uid or ""):
        n = (n * 31 + ord(c)) & 0xFFFFFFFF
    return n % 12


@contextmanager
def open_index(root):
    file = root / ".chat-index" / "search.sqlite3"
    if file.parent.is_symlink() or file.is_symlink() or not file.is_file():
        raise FileNotFoundError
    db = sqlite3.connect(file.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        yield db
    finally:
        db.close()


def days(args, maximum=370):
    end = datetime.strptime(args["to"], "%Y-%m-%d").date() if args.get("to") else datetime.now(KST).date()
    start = datetime.strptime(args["from"], "%Y-%m-%d").date() if args.get("from") else end - timedelta(days=6)
    if not 0 <= (end - start).days < maximum:
        raise ValueError("기간을 확인해 주세요")
    return start, end


def broadcasts(db, args, maximum=370):
    params = []
    where = ["f.valid=1"]
    if args.get("session"):
        where.append("f.session=?")
        params.append(args["session"])
    else:
        start, end = days(args, maximum)
        where.append("date(f.opened,'unixepoch','+9 hours') BETWEEN ? AND ?")
        params.extend((str(start), str(end)))
    if args.get("streamer"):
        where.append("substr(f.path,1,instr(f.path,'/')-1)=?")
        params.append(args["streamer"])
    sql = """SELECT f.path id,f.channel,f.session session_id,f.opened,
            f.sha256 IS NOT NULL sealed,d.title,m.kind,count(*) messages,
            count(DISTINCT coalesce(m.uid,m.nickname)) participants,min(m.at) first,max(m.at) last
            FROM files f JOIN messages m ON f.path=m.path LEFT JOIN details d ON d.path=f.path
            WHERE """ + " AND ".join(where) + " GROUP BY f.path ORDER BY f.opened DESC,m.kind"
    items = [dict(r, streamer=r["id"].split("/")[0], started=started(r["id"], r["opened"])) for r in db.execute(sql, params)]
    # 방송 밖 파일도 그 세션의 방송 시작 시각(opened)을 같이 가진다. 같은 opened 안에서 종류로 정렬하면
    # 방송이 끝난 뒤의 방송 밖 기록이 방송 중 기록 아래로 가므로, 파일마다 수집을 시작한 시각으로 최신순 정렬한다.
    # 시작 시각이 같으면 마지막 채팅이 늦은 쪽을 위에 둔다
    items.sort(key=lambda r: (r["started"], r["last"] or "", r["opened"] or 0), reverse=True)
    return items


def started(path, opened):
    """파일 이름의 수집 시작 시각(epoch 초). 이름에 없으면 방송 시작 시각."""
    found = STAMP.match(path.rsplit("/", 1)[-1])
    if not found:
        return opened or 0
    return datetime.strptime(found[1], "%y%m%d_%Hh%Mm%Ss").replace(tzinfo=KST).timestamp()


def messages(db, args, paths, offset, limit, browser=False):
    if len(paths) > 900:
        raise ValueError("조회할 기록이 너무 많습니다")
    where = ["m.path IN (" + ",".join("?" for _ in paths) + ")"]
    params = list(paths)
    for key, column in (("user", "nickname"), ("query", "message"), ("uid", "uid")):
        if args.get(key):
            where.append(f"instr(m.{column},?)>0")
            params.append(args[key])
    if args.get("events"):
        where.append("m.event IN (" + ",".join("?" for _ in args["events"]) + ")")
        params.extend(args["events"])
    if args.get("broadcast"):
        for key, op in (("from", ">="), ("to", "<")):
            if args.get(key):
                stamp = datetime.strptime(args[key], "%Y-%m-%d %H:%M").replace(tzinfo=KST)
                if key == "to":
                    stamp += timedelta(minutes=1)
                where.append(f"m.at {op} ?")
                params.append(stamp.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
    condition = " AND ".join(where)
    total = db.execute("SELECT count(*) FROM messages m WHERE " + condition, params).fetchone()[0]
    tables = set()
    if browser:
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('badges','channel_badges')"
        )}
    has_badges = "badges" in tables
    has_channel_badges = "channel_badges" in tables
    columns = "m.path,m.at,m.nickname,m.message,m.event,"
    if browser:
        columns += "m.uid,i.icons"
        join = "LEFT JOIN icons i ON i.path=m.path AND i.offset=m.offset "
        if has_badges:
            columns += ",b.badges"
            join += "LEFT JOIN badges b ON b.path=m.path AND b.offset=m.offset "
    else:
        columns += "m.uid"
        join = ""
    results = db.execute(f"SELECT {columns} FROM messages m {join}WHERE {condition} "
                         "ORDER BY m.at,m.path,m.offset LIMIT ? OFFSET ?", [*params, limit, offset])
    rows = []
    if not browser:
        return dict(total=total, rows=[dict(row) for row in results])
    pending = []
    keys = set()
    channel_ids = set()
    for row in results:
        item = dict(row)
        item["color"] = nick_color(item.pop("uid"))
        item["icons"] = json.loads(item["icons"] or "{}")
        raw = item.pop("badges", None) if has_badges else None
        data = {}
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    data = parsed
            except ValueError:
                data = {}
        front = data.get("front")
        if isinstance(front, list):
            for key in front[:FRONT_MAX]:
                if isinstance(key, str) and HEX_KEY.fullmatch(key):
                    keys.add(key)
        mark = data.get("mark")
        if isinstance(mark, str) and HEX_KEY.fullmatch(mark):
            keys.add(mark)
        cid = data.get("channel")
        if has_channel_badges and isinstance(cid, str):
            channel_ids.add(cid)
        pending.append((item, data))
        rows.append(item)
    channel_map = {}
    if has_channel_badges and channel_ids:
        ids = sorted(channel_ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" for _ in chunk)
            for cid, key in db.execute(
                f"SELECT id,key FROM channel_badges WHERE id IN ({marks}) AND key IS NOT NULL", chunk
            ):
                if isinstance(key, str) and HEX_KEY.fullmatch(key):
                    channel_map[cid] = key
                    keys.add(key)
    ready = set()
    if keys:
        all_keys = sorted(keys)
        for i in range(0, len(all_keys), 500):
            chunk = all_keys[i:i + 500]
            marks = ",".join("?" for _ in chunk)
            for (key,) in db.execute(
                f"SELECT key FROM emojis WHERE key IN ({marks}) AND mime IS NOT NULL", chunk
            ):
                ready.add(key)
    for item, data in pending:
        front = data.get("front")
        badges_out = [k for k in front[:FRONT_MAX] if isinstance(k, str) and k in ready] if isinstance(front, list) else []
        marks_out = []
        mark_key = data.get("mark")
        if isinstance(mark_key, str) and mark_key in ready:
            marks_out.append(mark_key)
        cid = data.get("channel")
        ch_key = channel_map.get(cid) if isinstance(cid, str) else None
        if ch_key and ch_key in ready:
            marks_out.append(ch_key)
        item["look"] = dict(badges=badges_out, marks=marks_out)
    return dict(total=total, rows=rows)


def chatters(db, path, limit):
    sql = """SELECT nickname,uid,count(*) n FROM messages WHERE path=?
             GROUP BY uid, nickname ORDER BY n DESC,nickname LIMIT ?"""
    return [dict(row) for row in db.execute(sql, (path, limit))]
