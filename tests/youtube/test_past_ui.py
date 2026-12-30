"""방송 처음부터 녹화의 화면: 채널 카드의 진행과 그만 받기, 기록의 지난 부분 줄과 합치기 보류."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from conftest import CHANNEL
from live_recorder.core import store as st
from live_recorder.recording.engine import session_seconds
from test_settings_tabs import browser_site, open_page, until  # noqa: F401  (fixture)

NOW = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)  # 실시간 녹화가 받기 시작한 방송 시각


def _iso(hours=0.0):
    return (NOW + timedelta(hours=hours)).isoformat(timespec="milliseconds")


def _job(store, live_id, stop=9000):
    folder = store.record_root / "past"
    folder.mkdir(parents=True, exist_ok=True)
    name = str(folder / f"{live_id}.mp4")
    return store.create_past_job(
        platform="chzzk", channel_id=CHANNEL, live_id=live_id, title="방송", folder=str(folder), part_path=name + ".part",
        final_path=name, quality_label="720p", video_codec="h264", start_seq=0, stop_seq=stop, stop_time=_iso(),
        segment_seconds=2.0, variant={"codec": "h264", "height": 720})


def _with_job(h):
    h.add_channel(CHANNEL, "지난채널", output_dir="past", auto_record=False)
    h.store.update_past_job(_job(h.store, "L-card"), low=3240)


def test_length_of_the_past_part_is_the_broadcast_time_not_the_time_it_took():
    row = {"started_at": _iso(0), "ended_at": _iso(0.1), "first_media_time": _iso(-3), "last_media_time": _iso()}
    assert session_seconds({**row, "source": st.SOURCE_PAST}) == 3 * 3600
    assert session_seconds({**row, "source": "live"}) == 360


@pytest.mark.parametrize("browser_site", [_with_job], indirect=True)
def test_card_shows_progress_and_stops_and_history_marks_the_past_part(browser_site):  # noqa: F811
    store = browser_site["store"]
    page = open_page(browser_site, width=1280)
    line = f'#channel-list .card[data-channel="{CHANNEL}"] .card-past'
    page.wait_for_selector(line)
    assert page.inner_text(line + " .ell") == "지난 부분 잠시 멈춤 3.2/5.0시간"
    box = page.evaluate("s => { const n = document.querySelector(s); return [n.scrollWidth, n.clientWidth]; }", line)
    assert box[0] <= box[1]
    [job] = store.past_jobs(active=True)
    store.update_past_job(job["id"], status="running")
    until(page, f"document.querySelector('{line} .ell')?.textContent === '지난 부분 받는 중 3.2/5.0시간'", timeout=15)
    page.click(line + " button")  # 받아 둔 덩어리가 없으므로 파일 없이 끝난다
    until(page, f"!document.querySelector('{line}')", timeout=15)
    assert page.query_selector(".expand") is None  # 단추를 눌러 카드가 펼쳐지지 않는다
    assert (store.past_job(job["id"])["status"], store.past_job(job["id"])["reason"]) == ("stopped", "user_stop")

    # 기록: 지난 부분을 받은 때가 아니라 방송 시각에 놓고, 다 마무리할 때까지 합치기 단추 대신 까닭을 보인다
    mine = store.create_session(channel_id=CHANNEL, live_id="L-hist", title="방송", source="live", started_at=_iso(), ended_at=_iso(0.5),
                                first_media_time=_iso(), last_media_time=_iso(0.5), bytes=10, finalize_status="done",
                                final_path=str(store.record_root / "past" / "live.mp4"))
    jid = _job(store, "L-hist", stop=3600)
    past = store.finish_past_job(jid, "done", "past_done", session=dict(
        title="방송", started_at=_iso(0.1), ended_at=_iso(0.4), end_reason=st.END_BROADCAST, part_path=None,
        final_path=str(store.record_root / "past" / "front.mp4"), bytes=10, first_media_time=_iso(-2), last_media_time=_iso(),
        first_seq=0, last_seq=3599, clean_exit=1, finalize_status="pending"))
    page.goto(browser_site["url"] + "/#history")
    page.wait_for_selector(f"#sess-{past}")
    until(page, "document.querySelector('.merge-runs-strip')?.textContent.includes('지난 부분을 받은 뒤')")
    assert page.locator(".merge-runs-strip .merge-btn").count() == 0
    row = page.inner_text(f"#sess-{past} summary")
    assert "지난 부분" in row and "2:00:00" in row and "이어 받음" not in row
    other = page.inner_text(f"#sess-{mine} summary")
    assert "이어 받음" not in other and "끊겨 재접속" not in other
    ids = page.evaluate("[...document.querySelectorAll('#session-list details')].map((n) => n.id)")
    assert ids == [f"sess-{mine}", f"sess-{past}"]  # 늦은 방송 시각이 위
    store.update_session(past, finalize_status="done")
    page.reload()
    page.wait_for_selector(f"#sess-{past}")
    until(page, "document.querySelector('.merge-runs-strip') && !document.querySelector('.merge-runs-strip').textContent.includes('확인 중')")
    assert "지난 부분을 받은 뒤" not in page.inner_text(".merge-runs-strip")
    assert page.errors == []
