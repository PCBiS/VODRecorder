"""Keep image mirrors local. Never use sender-controlled request headers or redirects."""
import hashlib
import os
import tempfile
from http.client import HTTPException
from urllib.request import ProxyHandler, build_opener

from . import badges, chzzk
from .archive import obj
from .badges import allowed
from .chzzk import NoRedirect

LIMIT = 2 * 1024 * 1024


def key_for(url):
    return hashlib.sha256(url.encode()).hexdigest()[:32]


def enqueue(db, extras):
    keys = {}
    emojis = (obj(extras) or {}).get("emojis")
    if isinstance(emojis, dict):
        for name, url in emojis.items():
            if len(name) <= 100 and allowed(url):
                db.execute("INSERT OR IGNORE INTO emojis(key,url) VALUES(?,?)", (key_for(url), url))
                keys[name] = key_for(url)
    return keys


def enqueue_badges(db, raw_badges):
    if not isinstance(raw_badges, dict):
        return {}
    out = {}
    front = raw_badges.get("front")
    if isinstance(front, list):
        keys = []
        for url in front:
            if len(keys) >= badges.FRONT_MAX:
                break
            if badges.allowed(url):
                key = key_for(url)
                db.execute("INSERT OR IGNORE INTO emojis(key,url) VALUES(?,?)", (key, url))
                keys.append(key)
        if keys:
            out["front"] = keys
    url = badges.mark_url(raw_badges.get("mark"))
    if url:
        key = key_for(url)
        db.execute("INSERT OR IGNORE INTO emojis(key,url) VALUES(?,?)", (key, url))
        out["mark"] = key
    cid = raw_badges.get("channel")
    if isinstance(cid, str) and cid != "none" and badges.CHANNEL_BADGE.fullmatch(cid):
        db.execute("INSERT OR IGNORE INTO channel_badges(id) VALUES(?)", (cid,))
        out["channel"] = cid
    return out


def resolve_channel_badges(db, fetch_fn=None):
    unknown = {row[0] for row in db.execute("SELECT id FROM channel_badges WHERE key IS NULL").fetchall()}
    if not unknown:
        return 0
    content = (fetch_fn or chzzk.fetch)(badges.CHANNEL_BADGES_URL)
    data = content.get("data") if isinstance(content, dict) else None
    if not isinstance(data, list):
        return 0
    resolved = 0
    with db:
        for item in data:
            if not isinstance(item, dict):
                continue
            badge_id, url = item.get("badgeId"), item.get("imageUrl")
            if isinstance(badge_id, str) and badge_id in unknown and allowed(url):
                key = key_for(url)
                db.execute("INSERT OR IGNORE INTO emojis(key,url) VALUES(?,?)", (key, url))
                db.execute("UPDATE channel_badges SET key=? WHERE id=?", (key, badge_id))
                unknown.discard(badge_id)
                resolved += 1
    return resolved


def image_type(data):
    for magic, mime in ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"GIF87a", "image/gif"),
                        (b"GIF89a", "image/gif"), (b"\xff\xd8\xff", "image/jpeg")):
        if data.startswith(magic):
            return mime
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("unsupported image")


def download(root, key, url):
    if not allowed(url) or key_for(url) != key:
        raise ValueError("invalid image reference")
    folder = root
    for name in (".chzzk-emoji", "files"):
        folder = folder / name
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink():
            raise ValueError("unsafe directory")
    dest = folder / key
    if dest.is_symlink():
        raise ValueError("unsafe image")
    if dest.is_file():
        if dest.stat().st_size > LIMIT:
            raise ValueError("image too large")
        return image_type(dest.read_bytes())
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(url, timeout=5) as response:
        data = response.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("image too large")
        if response.headers.get("Content-Length") and int(response.headers["Content-Length"]) != len(data):
            raise ValueError("image length")
    mime = image_type(data)
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.close()
            os.replace(tmp.name, dest)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)
    return mime


def fetch_one(db, root, now):
    row = db.execute("SELECT key,url FROM emojis WHERE mime IS NULL AND retry<=? "
                     "ORDER BY retry,rowid LIMIT 1", (now,)).fetchone()
    if row:
        key, url = row
        try:
            mime = download(root, key, url)
        except (HTTPException, OSError, ValueError):
            mime = None
        with db:
            db.execute("UPDATE emojis SET mime=?,retry=? WHERE key=?", (mime, now + 3600, key))
    return bool(row)
