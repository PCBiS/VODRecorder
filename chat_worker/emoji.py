"""Keep image mirrors local. Never use sender-controlled request headers or redirects."""
import hashlib
import os
import tempfile
from http.client import HTTPException
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from .archive import obj
from .chzzk import NoRedirect

HOSTS = {"nng-phinf.pstatic.net", "ssl.pstatic.net"}
LIMIT = 2 * 1024 * 1024


def allowed(url):
    if not isinstance(url, str) or len(url) > 512 or not url.isascii() or not url.isprintable():
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and parts.netloc in HOSTS and " " not in url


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
