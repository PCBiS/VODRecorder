"""채널 수정 창의 녹화 중 안내. 녹화 중에 바꾼 설정은 다음 파일부터 적용된다는 것을 창과 저장 알림에서 알린다."""

import pytest

from test_settings_tabs import browser_site, open_page, until  # noqa: F401  (fixture를 이 모듈에서 쓴다)


def _with_channel(h):
    h.add_channel(quality="best")
    h.store.set_settings({"rewind_seconds": 0})


@pytest.mark.parametrize("browser_site", [_with_channel], indirect=True)
def test_edit_dialog_says_changes_apply_from_next_file_while_recording(browser_site, server):
    page = open_page(browser_site)
    edit = "#view-channels button[data-action=edit]"
    page.wait_for_selector(edit)
    page.click(edit)  # 녹화 전에는 안내가 없다
    assert page.is_visible("#channel-dialog") and not page.is_visible("#channel-recording-note")
    page.click("#channel-cancel")

    server.go_live(title="안내 시험")
    until(page, "document.querySelector('#view-channels .overlay.state.recording') !== null", timeout=30)
    page.click(edit)
    note = page.text_content("#channel-recording-note")
    assert page.is_visible("#channel-recording-note") and "다음 파일부터 적용됩니다" in note
    page.select_option("#channel-form [name=video_codec]", "hevc")
    page.click("#channel-form button[type=submit]")
    until(page, "!document.querySelector('#channel-dialog').open")
    until(page, "!document.querySelector('#toast').hidden")
    assert page.text_content("#toast") == "채널을 수정했습니다. 녹화 중인 파일에는 적용되지 않고 다음 파일부터 적용됩니다"
    assert browser_site["store"].get_channel(browser_site["store"].list_channels()[0].channel_id).video_codec == "hevc"
    assert page.errors == []
