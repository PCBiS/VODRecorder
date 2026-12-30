"""비밀번호를 바꾼 뒤 로그인 화면으로 넘어가는 순서.

비밀번호를 바꾸면 그 순간 세션이 끊긴다. 주기 조회가 그 사이에 401을 받아도 안내 문구를 다 보여 준 뒤
한 번만 넘어가야 한다. 실제 5초 주기에 기대지 않고, 요청을 붙잡아 두고 조회를 직접 돌려 순서를 만든다.
"""

from __future__ import annotations

import time

import pytest

from test_settings_tabs import PASSWORD, browser_site, open_page, until  # noqa: F401

NEW_PASSWORD = "new password value 123"
RESULT = "document.getElementById('password-result')?.textContent.includes('다시 로그인')"
NOTICE_SECONDS = 0.8  # 화면이 안내 문구를 보여 주는 시간
SLACK = 0.2  # 시험 쪽 관측 지연


def _password_form(site):
    page = open_page(site, hash_="#settings/account")
    page.click("#astab-password")
    page.wait_for_selector("#password-form")
    page.logins = []  # 이때부터 로그인 화면으로 가는 문서 요청
    page.on("request", lambda r: page.logins.append(r.url)
            if r.is_navigation_request() and r.url.endswith("/login") else None)
    return page


def _fill(page, current=PASSWORD):
    page.fill("#password-form [name=current]", current)
    page.fill("#password-form [name=new]", NEW_PASSWORD)
    page.fill("#password-form [name=confirm]", NEW_PASSWORD)


def _poll_gets_401(page):
    """주기 조회를 한 번 돌리고, 끊긴 세션으로 나간 조회가 401을 받을 때까지 기다린다."""
    with page.expect_response(lambda r: r.status == 401 and "/api/channels" in r.url):
        page.evaluate("tick()")
    page.wait_for_timeout(100)  # 화면이 그 401을 처리할 틈


def _expire_session(page):
    """세션을 끊는다. 화면의 주기 조회가 시험보다 먼저 401을 받아 넘어가지 않게 주기를 먼저 멈춘다."""
    page.evaluate("stopRefresh()")
    page.context.clear_cookies()


def _wait_for(pred, what, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError(f"시간 안에 되지 않았다: {what}")


def test_poll_401_before_the_response_does_not_leave_early(browser_site):
    """응답이 오기 전에 다른 조회가 401을 받아도 넘어가지 않는다. 폼이 채워진 채라 미저장 확인창이 뜨던 자리다."""
    page = _password_form(browser_site)
    held = []
    page.route("**/api/account/password", lambda route: held.append(route))
    _fill(page)
    page.click("#password-form button[type=submit]")
    _wait_for(lambda: (page.wait_for_timeout(20), held)[1], "비밀번호 요청 붙잡기")
    response = held[0].fetch()  # 서버는 비밀번호를 바꿨고 세션은 끊겼다. 화면은 아직 응답을 못 받았다
    assert response.status == 200

    _poll_gets_401(page)
    assert not page.url.endswith("/login") and page.dialogs == [] and page.logins == []

    held[0].fulfill(response=response)
    until(page, RESULT)
    shown = time.monotonic()
    page.wait_for_url("**/login", timeout=5000)
    assert time.monotonic() - shown >= NOTICE_SECONDS - SLACK
    assert page.logins == [browser_site["url"] + "/login"]
    assert page.dialogs == [] and page.errors == []


def test_poll_401_during_the_notice_does_not_cut_it_short(browser_site):
    """안내 문구가 떠 있는 동안 다른 조회가 401을 받아도 문구를 다 보여 준 뒤 한 번만 넘어간다."""
    page = _password_form(browser_site)
    _fill(page)
    page.click("#password-form button[type=submit]")
    until(page, RESULT)
    shown = time.monotonic()

    _poll_gets_401(page)
    assert not page.url.endswith("/login"), "안내 문구를 보여 주는 중에 넘어갔다"

    page.wait_for_url("**/login", timeout=5000)
    assert time.monotonic() - shown >= NOTICE_SECONDS - SLACK
    assert page.logins == [browser_site["url"] + "/login"]
    assert page.dialogs == [] and page.errors == []


def test_expired_session_goes_to_login_once(browser_site):
    """세션이 끊긴 뒤 한 번의 주기 조회에서 401이 둘 와도 로그인 화면으로는 한 번만 간다."""
    page = _password_form(browser_site)
    _expire_session(page)
    page.evaluate("tick()")
    page.wait_for_url("**/login", timeout=5000)
    page.wait_for_load_state("load")
    assert page.logins == [browser_site["url"] + "/login"]
    assert page.dialogs == [] and page.errors == []


def test_failed_change_keeps_the_usual_401_handling(browser_site):
    """바꾸지 못했으면(현재 비밀번호 틀림) 붙잡아 두기를 풀어, 그 뒤 세션이 끊기면 평소처럼 넘어간다."""
    page = _password_form(browser_site)
    _fill(page, current="wrong password value")
    with page.expect_response(lambda r: "/api/account/password" in r.url) as info:
        page.click("#password-form button[type=submit]")
    assert info.value.status == 401  # 현재 비밀번호가 틀렸다는 답이다. 세션은 살아 있다
    until(page, "document.getElementById('toast').textContent.includes('틀립니다')")
    page.wait_for_timeout(150)
    assert not page.url.endswith("/login")

    _expire_session(page)
    page.evaluate("tick()")
    page.wait_for_url("**/login", timeout=5000)
    assert page.errors == []
