"use strict";

// 출처마다 파일 순서대로 정렬값을 매긴 뒤, 모든 출처가 읽은 범위만 합친다.
const logMerge = (() => {
  function source() {
    return { rows: [], horizon: Infinity, older: null, newer: null, done: false, failed: false };
  }

  function stamp(text, fallback) {
    const time = Date.parse(text);
    return Number.isFinite(time) ? time : fallback;
  }

  function older(state, page) {
    let horizon = state.horizon;
    let order = state.rows[0]?.order ?? 0;
    const rows = page.entries.map(entry => {
      const key = Math.min(stamp(entry.ts, horizon), horizon);
      horizon = key;
      return { key, order: --order, entry };
    });
    horizon = Math.min(horizon, stamp(page.horizon_ts, horizon));
    return { ...state, rows: rows.reverse().concat(state.rows), horizon, older: page.older,
      newer: state.newer ?? page.newer ?? null, done: !page.older };
  }

  function newer(state, page) {
    const previous = state.rows.at(-1);
    let key = previous?.key ?? -Infinity;
    let order = previous?.order ?? 0;
    const rows = page.entries.slice().reverse().map(entry => {
      key = Math.max(stamp(entry.ts, key), key);
      return { key, order: ++order, entry };
    });
    return { ...state, rows: state.rows.concat(rows), newer: page.newer };
  }

  function failed() {
    return { ...source(), failed: true };
  }

  function visible(states) {
    const unfinished = states.filter(state => !state.done && !state.failed);
    const horizon = unfinished.reduce((max, state) => Math.max(max, state.horizon), -Infinity);
    return states.flatMap((state, source) => state.rows
      .filter(row => unfinished.length === 0 || row.key > horizon)
      .map(row => ({ ...row, source })))
      .sort((a, b) => (a.key - b.key) || (a.source - b.source) || (a.order - b.order));
  }

  return { source, older, newer, failed, visible };
})();
