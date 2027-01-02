"""닉네임 앞뒤의 배지 주소만 원본에 남긴다."""
import json

import pytest

from chat_worker import badges
from chat_worker.archive import Archive, record
from test_chat_worker import CHANNEL, MSG, NOW, SHOW

BASE = "https://ssl.pstatic.net/static/nng/glive/"
SUB = "https://nng-phinf.pstatic.net/glive/subscription/badge/x/1/1.png"


def image(name, **more):
    return dict(more, imageUrl=BASE + name)


FULL = dict(
    nickname="닉", userIdHash="user", userRoleCode="streaming_chat_manager", profileImageUrl="https://example.com/a.png",
    badge=image("icon/manager.png"), title=dict(name="채팅 관리자", color="#749ffe"), verifiedMark=True, verifiedMarkType="PARTNER",
    activityBadges=[image("badge/old.png", activated=True)],
    viewerBadges=[dict(order=1, badge=image("badge/global.png", scope="GLOBAL")),
                  dict(order=2, badge=image("badge/second.png", scope="CHANNEL")),
                  dict(order=1, badge=image("badge/first.png", scope="CHANNEL"))],
    streamingProperty=dict(realTimeDonationRanking=dict(badge=image("icon/cheese01.png")),
                           subscription=dict(tier=1, badge=dict(imageUrl=SUB)),
                           fevertimeLeaderBadges=[image("badge/fever.png")],
                           activatedAchievementBadgeIds=["medal_128", "none"]))


def test_order_and_only_addresses():
    found = badges.collect(FULL)
    assert found == dict(mark="PARTNER", channel="medal_128", front=[
        BASE + "icon/manager.png", BASE + "icon/cheese01.png", SUB, BASE + "badge/fever.png",
        BASE + "badge/first.png", BASE + "badge/second.png", BASE + "badge/global.png"])


def test_activity_badges_only_without_viewer_badges():
    profile = dict(activityBadges=[image("a.png", activated=True), image("b.png", activated=False)])
    assert badges.collect(profile) == dict(front=[BASE + "a.png"])
    assert badges.collect(profile | dict(viewerBadges=[])) == {}
    hidden = [dict(activatedV2=False, badge=image("c.png")), dict(activatedV2=True, badge=image("d.png"))]
    assert badges.collect(dict(viewerBadges=hidden)) == dict(front=[BASE + "d.png"])


@pytest.mark.parametrize("profile", [
    {}, dict(badge="x", streamingProperty=[], viewerBadges=[1, None, dict(badge=3, order="z")], verifiedMarkType=[]),
    dict(badge=dict(imageUrl="https://example.com/a.png"), verifiedMarkType="OTHER"),
    dict(badge=dict(imageUrl="http://ssl.pstatic.net/a.png"), streamingProperty=dict(activatedAchievementBadgeIds=["none", "a"])),
    dict(streamingProperty=dict(activatedAchievementBadgeIds=["../x"], subscription=dict(badge=None))),
])
def test_odd_profiles_leave_nothing(profile):
    assert badges.collect(profile) == {}
    row = record(CHANNEL, SHOW, MSG | dict(profile=dict(nickname="닉", userIdHash="user") | profile), False, NOW)
    assert row["message"] == "hello" and "badges" not in row


def test_korean_file_name_is_encoded():
    found = badges.collect(dict(viewerBadges=[dict(badge=image("icon/뱃지_a.png?x=1%20"))]))
    assert found == dict(front=[BASE + "icon/%EB%B1%83%EC%A7%80_a.png?x=1%20"])


def test_front_is_capped():
    many = [image(f"{i}.png", activated=True) for i in range(30)]
    assert len(badges.collect(dict(activityBadges=many))["front"]) == badges.FRONT_MAX


def test_archive_keeps_badges_and_duplicates_still_match(tmp_path):
    archive = Archive(tmp_path, CHANNEL)
    assert archive.write(SHOW, MSG | dict(profile=json.dumps(FULL)), False, NOW)
    assert not archive.write(SHOW, MSG, True, NOW)  # 배지가 달라도 같은 채팅이다
    line = next(tmp_path.glob("*/*.jsonl")).read_text()
    assert json.loads(line)["badges"] == badges.collect(FULL)
    assert "example.com" not in line and "#749ffe" not in line and "streaming_chat_manager" not in line


def test_mark_url_and_channel_badges_url():
    for mark in badges.MARKS:
        url = badges.mark_url(mark)
        assert url == f"https://ssl.pstatic.net/static/nng/glive/image/icon_{mark.lower()}_mark.png"
        assert badges.allowed(url)
    for bad in ("OTHER", "partner", "", None, [], 123):
        assert badges.mark_url(bad) is None
    assert badges.CHANNEL_BADGES_URL.startswith(
        "https://api.chzzk.naver.com/service/v1/badges/assets?"
    )
    assert "badgeType=CHANNEL_ACHIEVEMENT" in badges.CHANNEL_BADGES_URL
