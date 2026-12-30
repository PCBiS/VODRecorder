"""씨미 보안 시험 (test_security_fixes.py에서 떼어 옮김)."""


# ---- A7. 씨미 화면 해석의 시간 상한 ----
def test_cime_page_parsing_is_bounded():
    import time

    from live_recorder.platforms.cime import page

    body = '{"playback":' * 20000 + "x"  # 닫히지 않는 객체가 끝없이 이어진 화면
    t = time.monotonic()
    assert page.live_objects(body) == []
    assert time.monotonic() - t < page.MAX_SECONDS * 2 + 1
