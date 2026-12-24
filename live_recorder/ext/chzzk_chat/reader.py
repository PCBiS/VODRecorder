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
    columns = "m.path,m.at,m.nickname,m.message,m.event,"
    columns += "i.icons" if browser else "m.uid"
    join = "LEFT JOIN icons i ON i.path=m.path AND i.offset=m.offset " if browser else ""
    results = db.execute(f"SELECT {columns} FROM messages m {join}WHERE {condition} "
                         "ORDER BY m.at,m.path,m.offset LIMIT ? OFFSET ?", [*params, limit, offset])
    rows = []
    for row in results:
        item = dict(row)
        if browser:
            item["icons"] = json.loads(item["icons"] or "{}")
        rows.append(item)
    return dict(total=total, rows=rows)


def chatters(db, path, limit):
    sql = """SELECT nickname,uid,count(*) n FROM messages WHERE path=?
             GROUP BY uid, nickname ORDER BY n DESC,nickname LIMIT ?"""
    return [dict(row) for row in db.execute(sql, (path, limit))]
