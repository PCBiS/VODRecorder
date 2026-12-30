"""허브 로그 순서의 경계 예와 쪽 도착 순서가 다른 경우를 검사한다."""

import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[2] / "live_recorder/webui/views/log-merge.js"

SCRIPT = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { source, older, newer, failed, visible } = vm.runInThisContext(fs.readFileSync(process.argv[1], "utf8") + "\nlogMerge;");
const date = n => new Date(n * 1000).toISOString();
const row = (id, time) => ({ msg: id, ts: date(time) });
const page = (entries, horizon, done = false) => ({
  entries, older: done ? null : "more", horizon_ts: horizon === null ? null : date(horizon),
});
const ids = rows => rows.map(r => r.entry.msg);
const key = time => time * 1000;

function edges() {
  let a = older(source(), page([row("a8", 8), row("a14", 14)], 7));
  assert.deepEqual(a.rows.map(r => r.key), [key(8), key(8)]);
  let b = older(source(), page([row("b7", 7)], 7));
  assert.deepEqual(ids(visible([a, b])), ["a14", "a8"]);
  assert.deepEqual(ids(visible([a, source()])), []);

  a = older(a, page([], 4));
  assert.equal(a.horizon, key(4));
  a = older(a, page([row("a13", 13), row("a2", 2), row("a10", 10)], 2, true));
  assert.deepEqual(a.rows.map(r => r.key), [key(2), key(2), key(4), key(8), key(8)]);
  assert.deepEqual(ids(visible([a, b])), ["a14", "a8"]);
  assert.deepEqual(ids(visible([a, failed(b)])), ["a10", "a2", "a13", "a14", "a8"]);

  b = older(b, page([row("b14", 14), row("b1", 1)], 1, true));
  assert.deepEqual(ids(visible([a, b])), ["b1", "a10", "a2", "a13", "b14", "b7", "a14", "a8"]);
  a = newer(a, { entries: [row("new1", 1), row("new20", 20), row("new6", 6)] });
  assert.deepEqual(a.rows.slice(-3).map(r => r.key), [key(8), key(20), key(20)]);
  assert.deepEqual(ids(visible([a, b])).slice(-4), ["a8", "new6", "new20", "new1"]);

  const same = page([row("same", 5)], 5, true);
  assert.deepEqual(visible([older(source(), same), older(source(), same)]).map(r => r.source), [0, 1]);
  const undated = older(source(), page([{ msg: "undated" }], null, true));
  assert.deepEqual(ids(visible([undated])), ["undated"]);
}

let seed = 138941;
function next(n) {
  seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
  return seed % n;
}

function randomized() {
  for (let trial = 0; trial < 160; trial++) {
    const expected = [];
    const pages = Array.from({ length: 2 + next(5) }, (_, src) => {
      const input = Array.from({ length: 1 + next(51) }, (_, i) => ({
        entry: row(src + "/" + i, 1 + next(17)), keep: next(5) > 1,
      }));
      const out = [];
      while (input.length) {
        const group = input.splice(0, 1 + next(7));
        const horizon = Math.min(...group.map(r => Date.parse(r.entry.ts) / 1000));
        const entries = group.filter(r => r.keep).map(r => r.entry);
        expected.push(...entries.map(r => r.msg));
        out.push(page(entries, horizon, !input.length));
      }
      return out;
    });

    function arrive(pick) {
      const pending = pages.map(list => list.slice());
      const states = pages.map(source);
      let shown = [];
      while (pending.some(list => list.length)) {
        const available = pending.map((list, i) => list.length ? i : -1).filter(i => i >= 0);
        const i = available[pick(available.length)];
        states[i] = older(states[i], pending[i].shift());
        const result = ids(visible(states));
        if (shown.length) assert.deepEqual(result.slice(-shown.length), shown, "옛 쪽은 보이던 줄 앞에만 붙습니다");
        shown = result;
      }
      assert.deepEqual(shown.slice().sort(), expected.slice().sort());
      return shown;
    }

    assert.deepEqual(arrive(next), arrive(n => n - 1));
  }
}

({ edges, randomized }[process.argv[2]])();
"""


@pytest.mark.parametrize("scenario", ["edges", "randomized"])
def test_log_merge(scenario):
    if not shutil.which("node"):
        pytest.skip("node가 없습니다")
    run = subprocess.run(["node", "-e", SCRIPT, str(JS), scenario], capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr
