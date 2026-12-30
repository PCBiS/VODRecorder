"""브라우저에서 허브 파일 탭을 열어 실제 파일 변경 경로를 확인한다."""

from __future__ import annotations

import time
from urllib.parse import urlparse

import pytest

from live_recorder.core import link
from live_recorder.hub import filedesk, postproc
from live_recorder.postproc import client as postproc_client
from live_recorder.postproc import leftovers
from live_recorder.postproc.owned import INBOX
from reencode_worker import protocol
from test_hub_files import file_site, rig  # noqa: F401 (fixture)
from test_hub_screens import _login_hub_page, _playwright, _start_server
from test_postproc_leftovers import INCOMING, selection
from test_settings_tabs import browser_site, open_page  # noqa: F401 (fixture)


@pytest.fixture
def file_page(file_site, monkeypatch):  # noqa: F811
    srv, thread, url = _start_server(file_site.app)
    try:
        with _playwright(monkeypatch)() as p, p.chromium.launch() as browser:
            page = _login_hub_page(browser, url)
            yield file_site, page
            assert page.errors == []
    finally:
        srv.should_exit = True
        thread.join(10)


def fits_file_view(page):
    for width, height in [(945, 940), (750, 750), (390, 844)]:
        page.set_viewport_size({"width": width, "height": height})
        wide, high = page.evaluate("[document.documentElement.scrollWidth, document.documentElement.scrollHeight]")
        assert wide <= width
        if width > 390:
            assert high <= height
    page.set_viewport_size({"width": 945, "height": 940})


def test_hub_opens_the_files_hash_and_changes_a_file_in_an_off_platform(rig, file_page):  # noqa: F811
    site, page = file_page
    site.store.set_settings({"fm_enabled": True})
    site.ctx.forget_settings()
    own = rig.owners["cime"]
    rig.store.choose("cime", False)
    for i in range(30):
        (own.folder / "가" / f"긴-이름의-파일-{i:02}.mp4").write_bytes(b"x")
    original = own.folder / "가" / "원본.mp4"
    original.write_bytes(b"test")
    paths = []
    page.on("request", lambda req: paths.append(urlparse(req.url).path))
    page.evaluate("location.hash = '#files'")
    page.wait_for_selector("#view-files:not([hidden]) #fm-root option", state="attached")
    assert page.url.endswith("/#files")
    key = rig.key(own.folder)
    page.select_option("#fm-root", key)
    assert page.locator("#fm-root option:checked").text_content() == "플랫폼: cime (꺼짐)"
    page.get_by_role("button", name="가/", exact=True).click()
    page.wait_for_selector("tr[data-entry='원본.mp4']")
    assert page.locator("#fm-crumbs").get_by_role("button", name="가", exact=True).is_visible()

    fits_file_view(page)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("""() => { const range = document.createRange();
        range.selectNode(document.querySelector("#fm-root").previousSibling);
        return range.getClientRects().length; }""") == 1  # "허용 루트"가 꺾이지 않는다
    page.set_viewport_size({"width": 945, "height": 940})

    page.get_by_role("checkbox", name="원본.mp4 선택").check()
    page.keyboard.press("F2")
    page.get_by_role("textbox", name="새 이름").fill("새 이름")
    change = page.get_by_role("button", name="바꾸기")
    for status, note, errors in [
        (503, filedesk.NOT_ANSWERING, [link.LinkError("transport", unsent=True)]),
        (504, filedesk.NO_RESULT, [link.LinkError("transport")] * 100),
    ]:
        own.refuse[:] = errors
        with page.expect_response(lambda res: res.url.endswith("/api/files/rename")) as done:
            change.click()
        assert done.value.status == status
        page.wait_for_selector(".fm-dlg .form-error:not([hidden])")
        assert page.locator(".fm-dlg .form-error").text_content() == note
        assert original.exists()
    own.refuse.clear()
    change.click()
    page.wait_for_selector("tr[data-entry='새 이름.mp4']")
    assert not original.exists() and original.with_name("새 이름.mp4").read_bytes() == b"test"
    assert not any(path.startswith("/api/merges/fragments") for path in paths)
    assert not page.evaluate("Boolean(VIEWS.files.tick)")

    page.get_by_role("button", name="새 이름.mp4 메뉴").click()
    page.locator('#fm-menu [data-action="move"]').click()
    dialog = page.locator(".fm-dlg[open]")
    assert "플랫폼: cime (꺼짐)" in dialog.get_by_label("허용 루트").locator("option").all_text_contents()
    dialog.get_by_role("button", name="취소", exact=True).click()


OFF_NOTE = "파일 관리자를 쓸 수 없습니다(파일 관리자가 꺼져 있습니다). 설정에서 켜십시오"


def check_disabled_files(page, url):
    console_errors, bad_responses, file_calls = [], [], []
    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
    page.on("response", lambda res: bad_responses.append((res.status, res.url)) if res.status >= 400 else None)
    page.on("request", lambda req: file_calls.append(req.url) if urlparse(req.url).path.startswith("/api/files/") else None)
    page.goto(url + "/#files")
    page.get_by_text(OFF_NOTE, exact=True).wait_for()
    assert not page.is_visible("#fm-panel")
    assert not page.is_visible("#fm-tablewrap")
    assert bad_responses == []
    assert console_errors == []
    assert file_calls == []


def test_disabled_files_tab_in_hub_does_not_request_file_data(file_page):
    _site, page = file_page
    check_disabled_files(page, page.url.split("/#", 1)[0].rstrip("/"))


def test_disabled_files_tab_in_standalone_does_not_request_file_data(browser_site):  # noqa: F811
    page = open_page(browser_site)
    check_disabled_files(page, browser_site["url"])
    assert page.errors == []


def enable_postproc(site, rig, tmp_path, monkeypatch):
    (rig.record / protocol.STAGING_NAME).mkdir()
    queue = tmp_path / "queue"
    queue.mkdir()
    monkeypatch.setenv(postproc_client.QUEUE_ENV, str(queue))
    monkeypatch.setenv("REENCODE_WORKER_TEST_NOMOUNT", "1")
    site.ctx.postproc = postproc.build(rig.cfg, rig.receiver)
    assert site.ctx.postproc.queue == queue
    site.ctx.postproc.caps = {
        "ffmpeg": "ffmpeg", "cpu_count": 2, "devices": [], "checked_at": time.time(),
        "rows": [{"codec": "hevc", "codec_label": "HEVC", "method": "software", "method_label": "소프트웨어",
                  "device": None, "encoder": "libx265", "state": "ok", "detail": "", "default_rate": "crf",
                  "rates": [{"rate": "crf", "label": "CRF", "ok": True}]}],
    }
    site.store.set_settings({"fm_enabled": True})


@pytest.mark.parametrize("file_site", [enable_postproc], indirect=True)
def test_hub_postproc_config_and_file_menu(rig, file_page):  # noqa: F811
    site, page = file_page
    owner = rig.owners["chzzk"]
    (owner.folder / "영상.mp4").write_bytes(b"sample")
    page.locator('.tab[data-view="settings"]').click()
    assert page.locator("#settings-tabs button").all_text_contents() == [
        "플랫폼", "알림", "파일 관리자", "후처리", "화면", "계정·보안", "정보",
    ]
    page.locator("#stab-postprocess").click()
    form = page.locator("#postprocess-root form")
    form.locator("[name=quality]").fill("29")
    with page.expect_response(lambda res: res.url.endswith("/api/reencode/config") and res.request.method == "PUT") as saved:
        form.get_by_role("button", name="저장", exact=True).click()
    assert saved.value.ok and saved.value.json()["quality"] == site.ctx.postproc.config["quality"] == 29
    fits_file_view(page)

    def jobs(route):
        reply = route.fetch()
        running = {"id": 10, "state": "running", "progress": .42, "source": "다른 영상.mp4", "output": "결과.mp4",
                   "source_info": {"codec": "h264"}, "codec": "hevc", "method": "software", "quality": 29}
        route.fulfill(response=reply, json={**reply.json(), "jobs": [running]})

    page.route("**/api/reencode/jobs", jobs)
    page.locator('.tab[data-view="files"]').click()
    page.locator("#re-files .re-now-facts").filter(has_text="42%").wait_for()
    page.get_by_role("button", name="영상.mp4 메뉴").click()
    page.locator('#fm-menu [data-action="re-run"]').click()
    page.locator(".fm-dlg[open]").get_by_role("heading", name="후처리", exact=True).wait_for()
    assert page.locator(".fm-dlg .fm-dfile").text_content() == "영상.mp4"
    page.locator(".fm-dlg").get_by_role("button", name="취소", exact=True).click()
    fits_file_view(page)


def test_hub_without_a_queue_has_no_postproc_tab_assets_or_requests(file_page):
    _site, page = file_page
    seen = []
    page.on("request", lambda req: seen.append(urlparse(req.url).path))
    page.goto(page.url.split("/#", 1)[0].rstrip("/") + "/#settings/postprocess")
    page.locator("#view-settings:not([hidden])").wait_for()
    assert page.locator("#stab-postprocess, #spanel-postprocess, #re-files").count() == 0
    page.locator('.tab[data-view="files"]').click()
    page.locator("#files-note").filter(has_text=OFF_NOTE).wait_for()
    assert not any(path.startswith(("/api/reencode/", "/static/ext/reencode/")) for path in seen)


LEFTOVERS = "/api/reencode/leftovers"


def enable_postproc_with_hello(site, rig, tmp_path, monkeypatch):
    enable_postproc(site, rig, tmp_path, monkeypatch)
    client = site.ctx.postproc
    protocol.write_json(client.queue / "worker" / "hello.json", {"seq": 1, "at": time.time(), "running": None})
    client._read_hello()


@pytest.mark.parametrize("file_site", [enable_postproc_with_hello], indirect=True)
def test_hub_leftovers_confirm_delete_and_reload_after_refusal(rig, file_page):  # noqa: F811
    _site, page = file_page
    page.locator('.tab[data-view="settings"]').click()

    def open_leftovers():
        with page.expect_response(lambda res: res.url.endswith(LEFTOVERS), timeout=8000) as loaded:
            page.locator("#stab-postprocess").click()
        assert loaded.value.ok
        return loaded.value.json()

    box = page.locator("#re-leftovers")
    assert open_leftovers() == {"items": [], "truncated": False}
    assert not box.is_visible()

    rig.store.choose("cime", False)
    inbox = rig.owners["cime"].folder / INBOX
    inbox.mkdir(exist_ok=True)
    file = inbox / INCOMING
    file.write_bytes(b"x" * 2048)
    blocked = rig.record / protocol.STAGING_NAME / "만드는 중.part"
    blocked.touch()
    page.locator("#stab-general").click()
    first = next(item for item in open_leftovers()["items"] if item["name"] == file.name)
    row = box.get_by_role("row").filter(has_text=file.name)
    row.wait_for()
    expected_time = page.evaluate("(mtime) => formatWhen(mtime * 1000)", first["mtime"])
    assert row.get_by_role("cell").all_text_contents() == [file.name, "cime", "2.0 KiB", expected_time, "지우기"]
    protected = box.get_by_role("row").filter(has_text=blocked.name)
    assert protected.get_by_text("작업 중인 임시 파일입니다", exact=True).is_visible()
    assert protected.get_by_role("cell").nth(1).text_content() == "허브"
    assert protected.get_by_role("button").count() == 0
    fits_file_view(page)

    posts = []
    page.on("request", lambda req: posts.append(req.post_data_json) if req.url.endswith(LEFTOVERS + "/delete") else None)
    row.get_by_role("button", name="지우기", exact=True).click()
    confirm = box.locator(".inline-confirm")
    confirm.get_by_text("되돌릴 수 없습니다.", exact=False).wait_for()
    confirm.get_by_role("button", name="취소", exact=True).click()
    assert posts == [] and file.stat().st_size == 2048

    row.get_by_role("button", name="지우기", exact=True).click()
    file.write_bytes(b"x" * 4096)
    with page.expect_response(lambda res: res.url.endswith(LEFTOVERS + "/delete")) as refused,          page.expect_response(lambda res: res.url.endswith(LEFTOVERS), timeout=8000) as refreshed:
        confirm.get_by_role("button", name="지우기", exact=True).click()
    assert refused.value.status == 409 and posts == [selection(first)]
    page.locator("#re-leftovers-error").filter(has_text="결과 파일이 바뀌었습니다. 목록을 새로 고치십시오").wait_for()
    row.get_by_text("4.0 KiB", exact=True).wait_for()
    latest = next(item for item in refreshed.value.json()["items"] if item["name"] == file.name)

    row.get_by_role("button", name="지우기", exact=True).click()
    with page.expect_response(lambda res: res.url.endswith(LEFTOVERS + "/delete")) as removed,          page.expect_response(lambda res: res.url.endswith(LEFTOVERS), timeout=8000):
        confirm.get_by_role("button", name="지우기", exact=True).click()
    row.wait_for(state="detached")
    assert removed.value.json() == {"deleted": 1} and posts == [selection(first), selection(latest)]
    assert not file.exists() and blocked.exists() and not page.locator("#re-leftovers-error").is_visible()


@pytest.mark.parametrize("file_site", [enable_postproc], indirect=True)
def test_hub_leftovers_shows_if_the_list_was_truncated(rig, file_page, monkeypatch):  # noqa: F811
    _site, page = file_page
    stage = rig.record / protocol.STAGING_NAME
    for name in ("첫 번째.part", "두 번째.part"):
        (stage / name).touch()
    monkeypatch.setattr(leftovers, "LIMIT", 1)
    page.locator('.tab[data-view="settings"]').click()
    page.locator("#stab-postprocess").click()
    page.locator("#re-leftovers-truncated").wait_for(timeout=8000)
    assert page.locator("#re-leftovers-truncated").text_content() == "표시하지 못한 결과가 더 있습니다."
    assert page.locator("#re-leftovers-body tr").count() == 1
    assert len(list(stage.iterdir())) == 2


@pytest.mark.parametrize("file_site", [enable_postproc], indirect=True)
def test_a_late_leftover_list_does_not_replace_a_newer_one(file_page):
    _site, page = file_page
    page.locator('.tab[data-view="settings"]').click()
    page.locator("#stab-postprocess").click()
    page.locator("#postprocess-root form").wait_for()
    held = []
    page.route("**" + LEFTOVERS, lambda route: held.append(route))
    page.evaluate("() => { window.reads = [reLoadLeftovers(), reLoadLeftovers()]; }")
    for _ in range(100):
        if len(held) == 2:
            break
        page.wait_for_timeout(20)
    first, second = held
    item = {"kind": "hub", "platform": None, "name": "새 목록.part", "size": 1, "mtime": 1, "stamp": "1", "deletable": False, "reason": "까닭"}
    second.fulfill(json={"items": [item], "truncated": False})
    page.get_by_text("새 목록.part", exact=True).wait_for()
    first.fulfill(json={"items": [], "truncated": False})
    page.evaluate("Promise.all(window.reads)")
    assert page.get_by_text("새 목록.part", exact=True).is_visible()
