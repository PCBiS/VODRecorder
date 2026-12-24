"""채널 카드 펼친 창과 확장 접점.

- 펼치는 자리(순수 함수 expandPlace): 카드가 화면의 어느 쪽에 있든 창은 반대쪽으로 펼친다(11시 → 5시, 12시 → 6시,
  1시 → 7시, 가운데 → 사방). 창은 늘 범위 안이다.
- 요청 간격(makeCooldown)과 자르기(expandInset).
- 브라우저: 확장이 없으면 녹화 값으로 같은 격자를 채우고, 창 안에 스크롤이 생기지 않는다(넓은·좁은 화면).
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from test_settings_tabs import browser_site, open_page, until  # noqa: F401

UI = Path(__file__).resolve().parent.parent / "live_recorder" / "webui"

PLACE_SCRIPT = r"""
const fs = require("fs"), vm = require("vm");
const noop = () => {};
const ctx = { registerView: noop, registerBackground: noop, window: { addEventListener: noop }, document: { addEventListener: noop },
  Date, Math, Number, Set, Map, Array, Object, JSON };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8") + ";this.out = { expandPlace, expandInset, makeCooldown };", ctx);
const { expandPlace, expandInset, makeCooldown } = ctx.out;
const view = { left: 16, top: 72, right: 1264, bottom: 884 };  // 1280x900, 머리줄 60
const W = 300, H = 280;
const cards = {
  c11: { left: 40, top: 90, width: W, height: H },
  c12: { left: 640 - W / 2, top: 90, width: W, height: H },
  c01: { left: 1240 - W, top: 90, width: W, height: H },
  mid: { left: 640 - W / 2, top: 478 - H / 2, width: W, height: H },
  c07: { left: 40, top: 860 - H, width: W, height: H },
};
const out = {};
for (const [k, c] of Object.entries(cards)) out[k] = { card: c, p: expandPlace(c, view) };
out.small = expandPlace(cards.mid, { left: 16, top: 72, right: 784, bottom: 484 });
out.narrow = expandPlace({ left: 10, top: 100, width: 370, height: 300 }, { left: 16, top: 72, right: 374, bottom: 828 }, { narrow: true });
out.clip = expandInset(out.c11.p, cards.c11);
out.clipNeg = expandInset({ x: 100, y: 100, w: 500, h: 300 }, { left: 0, top: 0, width: 900, height: 600 });
let t = 1000000;
const cd = makeCooldown(30, () => t);
const cdo = [cd.take(), cd.take(), cd.left()];
t += 29500; cdo.push(cd.left(), cd.take());
t += 600; cdo.push(cd.take(), cd.left());
t += 30000; cd.hold(10); cdo.push(cd.left(), cd.take());
out.cool = cdo;
console.log(JSON.stringify(out));
"""


def _node():
    if not shutil.which("node"):
        pytest.skip("node가 없다")
    run = subprocess.run(["node", "-e", PLACE_SCRIPT, str(UI / "views" / "channels.js")], capture_output=True, text=True,
                         check=True)
    return json.loads(run.stdout)


def center(r):
    return r["left"] + r["width"] / 2, r["top"] + r["height"] / 2


def pcenter(p):
    return p["x"] + p["w"] / 2, p["y"] + p["h"] / 2


def inside(p, view=(16, 72, 1264, 884)):
    return p["x"] >= view[0] - 0.01 and p["y"] >= view[1] - 0.01 and p["x"] + p["w"] <= view[2] + 0.01 \
        and p["y"] + p["h"] <= view[3] + 0.01


def test_expand_direction_follows_card_position():
    out = _node()
    for k in ("c11", "c12", "c01", "mid", "c07"):
        assert inside(out[k]["p"]), k
        assert out[k]["p"]["w"] == 1000 and out[k]["p"]["h"] == 600  # 기준 크기가 들어가는 화면
    (cx, cy), (wx, wy) = center(out["c11"]["card"]), pcenter(out["c11"]["p"])
    assert wx > cx and wy > cy  # 11시 카드 → 5시 쪽으로
    (cx, cy), (wx, wy) = center(out["c12"]["card"]), pcenter(out["c12"]["p"])
    assert abs(wx - cx) < 1 and wy > cy  # 12시 → 6시
    (cx, cy), (wx, wy) = center(out["c01"]["card"]), pcenter(out["c01"]["p"])
    assert wx < cx and wy > cy  # 1시 → 7시
    (cx, cy), (wx, wy) = center(out["mid"]["card"]), pcenter(out["mid"]["p"])
    assert abs(wx - cx) < 1 and abs(wy - cy) < 1  # 가운데 → 사방
    (cx, cy), (wx, wy) = center(out["c07"]["card"]), pcenter(out["c07"]["p"])
    assert wx > cx and wy < cy  # 7시 → 1시
    assert out["c11"]["p"]["fx"] < 0.5 and out["c01"]["p"]["fx"] > 0.5 and out["c12"]["p"]["fx"] == 0.5


def test_expand_scales_down_and_narrow_fills_view():
    out = _node()
    s = out["small"]  # 768x412 범위: 같은 비율로 줄인다
    assert abs(s["w"] / s["h"] - 1000 / 600) < 0.01 and s["h"] <= 412 + 0.01 and s["w"] <= 768 + 0.01
    assert inside(s, (16, 72, 784, 484))
    n = out["narrow"]
    assert n["narrow"] is True and (n["x"], n["y"], n["w"], n["h"]) == (16, 72, 358, 756)


def test_expand_clip_never_negative():
    out = _node()
    assert out["clip"].startswith("inset(") and out["clip"].endswith("round 18px)")
    assert "-" not in out["clip"] and "-" not in out["clipNeg"]
    assert out["clipNeg"] == "inset(0px 0px 0px 0px round 18px)"


def test_cooldown_is_shared_and_counts_down():
    # take, 바로 다시 take(거절), 남은 30초 / 29.5초 뒤 남은 1초·거절 / 30.1초 뒤 허용·남은 30초 / hold(10)
    assert _node()["cool"] == [True, False, 30, 1, False, True, 30, 10, False]


# ---- 브라우저(확장 없음: 작업기를 붙이지 않은 화면) ----
CH = "ab" * 16


def _with_channel(h):
    h.add_channel(CH, "펼침채널", auto_record=False)


def _overflow(page):
    return page.evaluate("""() => {
      const n = document.querySelector('.expand');
      const parts = [n, ...n.querySelectorAll('.expand-side, .expand-kv, .expand-foot, .expand-media')];
      return parts.filter((x) => x.clientHeight && x.scrollHeight > x.clientHeight + 1)
        .map((x) => [x.className, x.scrollHeight, x.clientHeight]);
    }""")


@pytest.mark.parametrize("browser_site", [_with_channel], indirect=True)
@pytest.mark.parametrize("size", [(1280, 900), (390, 844), (900, 520)])
def test_expand_without_extension_fits_without_scroll(browser_site, size):
    page = open_page(browser_site, width=size[0])
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.wait_for_selector(f'#channel-list .card[data-channel="{CH}"]')
    page.click(f'#channel-list .card[data-channel="{CH}"] .card-title')
    page.wait_for_selector(".expand")
    until(page, "document.querySelectorAll('.expand .expand-cell').length > 0")
    page.wait_for_timeout(400)  # 펼치기 애니메이션(340 ms)이 끝난 뒤
    assert _overflow(page) == []
    info = page.evaluate("""() => {
      const n = document.querySelector('.expand');
      const r = n.getBoundingClientRect();
      return { cells: [...n.querySelectorAll('.expand-cell .lbl')].filter((x) => x.offsetParent).map((x) => x.textContent),
               board: n.querySelector('.expand-board').hidden, foot: n.querySelector('.expand-foot').hidden,
               narrow: n.classList.contains('narrow'), lock: document.documentElement.classList.contains('expand-lock'),
               inView: r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight,
               pageScroll: getComputedStyle(document.body).overflow,
               name: n.querySelector('.expand-name').textContent };
    }""")
    assert info["board"] and info["foot"]  # 확장 칸이 없으면 위쪽 판·아래 칸은 숨는다
    assert info["cells"][:2] == ["화질·코덱", "받은 양"] or "화질·코덱" in info["cells"]
    assert info["narrow"] is (size[0] < 760) and info["lock"] and info["pageScroll"] == "hidden" and info["inView"]
    assert info["name"] == "펼침채널"
    assert "null" not in page.text_content(".expand")  # 화질 값이 없는 녹화 채널: 빠진 칸이 글자로 들어가지 않는다
    page.keyboard.press("Escape")
    until(page, "!document.querySelector('.expand') && !document.documentElement.classList.contains('expand-lock')")
    assert page.errors == []


@pytest.mark.parametrize("browser_site", [_with_channel], indirect=True)
def test_expand_buttons_and_outside_click(browser_site):
    page = open_page(browser_site)
    page.click(f'#channel-list .card[data-channel="{CH}"] .card-title')
    page.wait_for_selector(".expand")
    labels = page.evaluate("[...document.querySelectorAll('.expand-buttons .btn')].map((b) => b.textContent)")
    assert labels == ["지금 녹화", "수정"]
    # 카드 안의 단추(자동 스위치 등)를 눌러서는 열리지 않는다
    page.mouse.click(5, 890)  # 바깥(어두운 막)
    until(page, "!document.querySelector('.expand')")
    page.click(f'#channel-list .card[data-channel="{CH}"] .switch')
    page.wait_for_timeout(300)
    assert page.query_selector(".expand") is None
    page.click(f'#channel-list .card[data-channel="{CH}"] .card-title')
    page.click(".expand-buttons .btn:last-child")  # 수정: 창을 닫고 수정 창을 연다
    page.wait_for_selector("#channel-dialog[open]")
    assert page.query_selector(".expand") is None
    assert page.evaluate("document.getElementById('channel-ext-edit').hidden") is True  # 확장 칸이 없으면 숨김
    assert page.errors == []
