"""Badges shown beside a nickname: image addresses and mark names only, nothing else from the profile."""
import re
from string import punctuation
from urllib.parse import quote, urlsplit

HOSTS = {"nng-phinf.pstatic.net", "ssl.pstatic.net"}
FRONT_MAX = 9
MARKS = ("PARTNER", "CHALLENGER", "OFFICIAL")
MARK_URL = "https://ssl.pstatic.net/static/nng/glive/image/icon_{}_mark.png"
CHANNEL_BADGES_URL = "https://api.chzzk.naver.com/service/v1/badges/assets?badgeType=CHANNEL_ACHIEVEMENT&size=100&page=0"
CHANNEL_BADGE = re.compile(r"[A-Za-z0-9_-]{1,80}")


def mark_url(mark):
    return MARK_URL.format(mark.lower()) if isinstance(mark, str) and mark in MARKS else None


def allowed(url):
    if not isinstance(url, str) or len(url) > 512 or not url.isascii() or not url.isprintable():
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and parts.netloc in HOSTS and " " not in url


def part(value, key):
    found = value.get(key) if isinstance(value, dict) else None
    return found if isinstance(found, dict) else {}


def rows(value, key):
    found = value.get(key) if isinstance(value, dict) else None
    return [row for row in found if isinstance(row, dict)] if isinstance(found, list) else []


def collect(profile):
    """The official web order: role, donation rank, subscription, fever time, then activity badges
    (channel ones first) before the name; the verified mark and the first channel badge after it."""
    more = part(profile, "streamingProperty")
    front = [part(profile, "badge").get("imageUrl"),
             part(part(more, "realTimeDonationRanking"), "badge").get("imageUrl"),
             part(part(more, "subscription"), "badge").get("imageUrl"),
             *(row.get("imageUrl") for row in rows(more, "fevertimeLeaderBadges"))]
    if isinstance(profile.get("viewerBadges"), list):
        viewer = [row for row in rows(profile, "viewerBadges") if row.get("activatedV2", True)]
        viewer.sort(key=lambda row: (part(row, "badge").get("scope") != "CHANNEL",
                                     row["order"] if type(row.get("order")) is int else 0))
        front += [part(row, "badge").get("imageUrl") for row in viewer]
    else:
        front += [row.get("imageUrl") for row in rows(profile, "activityBadges") if row.get("activated")]
    out = {}
    # Some badge file names are Korean. A stored address is always plain ASCII.
    front = [quote(url, safe=punctuation) for url in front if isinstance(url, str) and url.isprintable()]
    if front := [url for url in front if allowed(url)][:FRONT_MAX]:
        out["front"] = front
    if profile.get("verifiedMarkType") in MARKS:
        out["mark"] = profile["verifiedMarkType"]
    ids = more.get("activatedAchievementBadgeIds")
    if isinstance(ids, list) and ids and isinstance(ids[0], str) and ids[0] != "none" and CHANNEL_BADGE.fullmatch(ids[0]):
        out["channel"] = ids[0]
    return out
