"""설정 화면의 틀과 허브 몫·플랫폼 몫이 서로 기대지 않는다."""

import json
from pathlib import Path
import re

import pytest

from live_recorder.web.app import CORE_SCRIPTS
from test_settings_tabs import browser_site, open_page, until  # noqa: F401  (fixture)

VIEWS = Path(__file__).resolve().parents[2] / "live_recorder" / "webui" / "views"
FRAME, HUB, PLATFORM = "settings.js", "settings-hub.js", "settings-platform.js"
DECLARED = re.compile(r"^(?:async )?(?:function|const|let) (\w+)", re.M)


def code(name):
    lines = (VIEWS / name).read_text(encoding="utf-8").splitlines()
    return "\n".join(re.sub(r"(^|\s)//.*", "", line) for line in lines)


def test_shares_use_only_the_frame():
    names = {name: set(DECLARED.findall(code(name))) for name in (FRAME, HUB, PLATFORM)}
    assert "registerSettingsPart" in names[FRAME] and "loadApiKeys" in names[HUB] and "saveExtensions" in names[PLATFORM]
    for user, others in ((FRAME, (HUB, PLATFORM)), (HUB, (PLATFORM,)), (PLATFORM, (HUB,))):
        words = set(re.findall(r"\w+", code(user)))
        for other in others:
            assert not words & names[other], (user, other)


def test_the_frame_loads_before_the_shares():
    order = [path.rsplit("/", 1)[1] for path in CORE_SCRIPTS]
    assert order.index(FRAME) < min(order.index(HUB), order.index(PLATFORM))


@pytest.mark.parametrize("missing,part,key", [
    (HUB, "general", "display_date_format"),
    (HUB, "record", "merge_fragment_delete_days"),
    (PLATFORM, "general", "fm_zip_max_gib"),
    (PLATFORM, "account", "session_minutes"),
])
def test_the_frame_works_with_one_share(browser_site, missing, part, key):  # noqa: F811
    page = open_page(browser_site)

    def without(route):
        reply = route.fetch()
        body = reply.text()
        assert body.count(f"/static/views/{missing}") == 1
        route.fulfill(response=reply, body=body.replace(f" /static/views/{missing}", ""))

    page.route(lambda url: url.split("#")[0].rstrip("/") == browser_site["url"].rstrip("/"), without)
    page.reload()
    page.wait_for_selector("#view-channels:not([hidden])")
    assert page.locator(f'script[src$="{missing}"]').count() == 0
    page.click('.tab[data-view="settings"]')
    until(page, "settingsLoaded !== null")
    for name in page.evaluate("SETTINGS_PARTS"):
        page.click(f"#stab-{name}")
        assert page.is_visible(f"#spanel-{name}")
    page.click(f"#stab-{part}")
    if key.startswith("merge_"):
        page.click("#rstab-merge")
    form = page.locator(f'#spanel-{part} form[data-part="{part}"]')
    box = form.locator(f'[name="{key}"]')
    if box.evaluate("(n) => n.tagName") == "SELECT":
        value = "YYYY/MM/DD"
        box.select_option(value)
    else:
        value = int(box.input_value()) + 1
        box.fill(str(value))
    with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "PATCH") as saved:
        form.locator("button[type=submit]:visible").click()
    assert saved.value.ok and json.loads(saved.value.request.post_data) == {key: value}
    until(page, f"!partDirty('{part}')")
    assert page.errors == []
