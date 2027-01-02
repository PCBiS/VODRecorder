"""Off the receive loop: scan append-only sources, seal old files and mirror images."""
import asyncio
import shutil
import time
from contextlib import closing

from . import catalog, compress, emoji
from .protocol import publish
from .worklog import LOG

GIB = 1024**3


def update(root, *, stop=None, budget=None):
    deadline = time.monotonic() + budget if budget is not None else None
    with closing(catalog.connect(root)) as db:
        errors = catalog.scan(db, root, deadline=deadline, stop=stop)
        if (not errors and (not stop or not stop.is_set())
                and (deadline is None or time.monotonic() < deadline)
                and shutil.disk_usage(root).free >= 10 * GIB):
            compress.compress_one(db, root, time.time())
        files, invalid, packed = db.execute(
            "SELECT count(*),count(*) FILTER(WHERE valid=0),count(*) FILTER(WHERE sha256 IS NOT NULL) "
            "FROM files").fetchone()
        images, pending, failed = db.execute(
            "SELECT count(mime),count(*) FILTER(WHERE mime IS NULL),"
            "count(*) FILTER(WHERE mime IS NULL AND retry>0) FROM emojis").fetchone()
        return dict(state="degraded" if errors or invalid else "ready", files=files,
                    invalidFiles=invalid, scanErrors=errors, compressed=packed,
                    indexBytes=catalog.database(root).stat().st_size,
                    images=images, pendingImages=pending, failedImages=failed)


def pull_image(root):
    with closing(catalog.connect(root)) as db:
        return emoji.fetch_one(db, root, time.time())


def has_unknown_channel_badges(root):
    with closing(catalog.connect(root)) as db:
        return bool(db.execute("SELECT 1 FROM channel_badges WHERE key IS NULL LIMIT 1").fetchone())


def resolve_badges(root):
    with closing(catalog.connect(root)) as db:
        return emoji.resolve_channel_badges(db)


async def maintain(queue, root, stop):
    paused = False
    image = None
    next_retry = 0
    next_badges = 0
    check_badges = False
    next_scan = 0
    status = {}
    try:
        while not stop.is_set():
            stage = "image"
            try:
                if image and image.done():
                    finished, image = image, None
                    finished.result()
                    LOG.end("image_failed")
                stage = "index"
                if time.monotonic() >= next_scan:
                    free = shutil.disk_usage(root).free
                    paused = free < (12 if paused else 10) * GIB
                    status = {"state": "low_space"} if paused else await asyncio.to_thread(update, root, stop=stop, budget=5.0)
                    if status.get("scanErrors"):
                        LOG.begin("index_errors", files=status["scanErrors"])
                    elif not paused:
                        LOG.end("index_errors")
                    stage = "publish"
                    publish(queue, "storage.json", **status, freeBytes=free, at=int(time.time()))
                    LOG.end("storage_failed")
                    check_badges = not paused
                    next_scan = time.monotonic() + (30 if paused else 3)
                stage = "image"
                if not image and not paused and check_badges and time.time() >= next_badges:
                    check_badges = False
                    if await asyncio.to_thread(has_unknown_channel_badges, root):
                        next_badges = time.time() + 3600
                        image = asyncio.create_task(asyncio.to_thread(resolve_badges, root))
                if not image and status.get("pendingImages", 0) > status.get("failedImages", 0):
                    image = asyncio.create_task(asyncio.to_thread(pull_image, root))
                elif not image and status.get("failedImages") and time.time() >= next_retry:
                    next_retry = time.time() + 60
                    image = asyncio.create_task(asyncio.to_thread(pull_image, root))
            except Exception as exc:
                if stage == "image":
                    LOG.begin("image_failed", error=type(exc).__name__)
                else:
                    LOG.begin("storage_failed", stage=stage, error=type(exc).__name__)
                    # A damaged index or full queue must never take down recording.
                    # Exception text may contain archived data or URLs.
                    try:
                        publish(queue, "storage.json", state="error", at=int(time.time()))
                    except OSError:
                        pass
                    next_scan = time.monotonic() + 5
                    status = {}
            try:
                await asyncio.wait_for(stop.wait(), 1)
            except TimeoutError:
                pass
    finally:
        if image:
            await asyncio.gather(image, return_exceptions=True)
