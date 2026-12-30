"use strict";
// 기록 화면. 7일 타임라인과 녹화 목록. 뼈대(app.js)의 공통 함수를 쓰고 registerView로 자기 화면을 등록한다.

// ---- 기록 ----
const END_LABELS = { broadcast_end: "방송 종료", user_stop: "사용자 중지", stalled: "정체", error: "오류", server_shutdown: "서버 종료" };
const FINAL_LABELS = { done: "완료", failed: "실패", pending: "대기", running: "진행 중", skipped: "없음" };
const MERGE_LABELS = { queued: "합치기 대기", waiting: "합치기 대기", running: "합치는 중", paused: "녹화 중이라 일시정지", verifying: "검증 중", moving: "조각 옮기는 중", done: "합침", failed: "합치기 실패", rolled_back: "합치기 되돌림" };
const MERGE_ACTIVE = new Set(["queued", "waiting", "running", "paused", "verifying", "moving"]);
const DAY_MS = 86400000;
const KST_MS = 9 * 3600000;
const NOON_MS = 12 * 3600000;
const TIMELINE_DAYS = 7;
let weekOffset = 0; // 0이면 이번 주(오늘 줄까지). 1이면 그 앞 7일
let earliestMs = null; // 기록이 있을 수 있는 가장 이른 시각(서버가 준다). 모르면 null
const openRows = new Set();
const groupCheckCache = new Map();
const groupCheckPending = new Set();
const openMerges = new Set();
const HELD_RECHECK_MS = 30000; // 지난 부분을 받는 방송은 이만큼 지나면 다시 확인한다

// 한 줄은 KST 정오부터 다음 날 정오까지다. 줄의 시작 시각(UTC 밀리초)
function rowStartOf(ms) {
  return Math.floor((ms + KST_MS - NOON_MS) / DAY_MS) * DAY_MS + NOON_MS - KST_MS;
}

function kstParts(ms) {
  const d = new Date(ms + KST_MS);
  return { y: d.getUTCFullYear(), m: d.getUTCMonth() + 1, d: d.getUTCDate(), w: "일월화수목금토"[d.getUTCDay()], h: d.getUTCHours(), mi: d.getUTCMinutes(), s: d.getUTCSeconds() };
}

// 타임라인 줄과 주 선택 목록의 짧은 날짜 눈금
function dayLabel(ms) {
  const p = kstParts(ms);
  return `${p.m}/${p.d} (${p.w})`;
}

function kstLabel(ms, withSeconds) {
  return formatWhen(ms, { seconds: withSeconds });
}

// 세션 구간: 파일이 담은 방송 시각(첫·마지막 조각)이 녹화 시각과 가까우면(되감기 한도 안) 그것, 아니면 녹화 시작·끝.
// 진행 중이면 끝은 지금이다
const MEDIA_SLACK_MS = 2 * 3600000;
function near(mediaIso, wallMs) {
  const t = mediaIso ? Date.parse(mediaIso) : NaN;
  return Number.isFinite(t) && Math.abs(t - wallMs) <= MEDIA_SLACK_MS ? t : wallMs;
}

function span(s, now) {
  if (s.source === "past") { // 지난 부분은 나중에 받으므로 늘 방송 시각으로 놓는다
    const a = Date.parse(s.first_media_time), b = Date.parse(s.last_media_time);
    if (Number.isFinite(a) && Number.isFinite(b)) return [a, Math.max(a, b)];
  }
  const wallStart = Date.parse(s.started_at);
  const start = near(s.first_media_time, wallStart);
  let end = s.ended_at ? near(s.last_media_time, Date.parse(s.ended_at)) : now;
  if (!(end > start)) end = start;
  return [start, end];
}

function sessionSeconds(s, now) {
  if (s.media_seconds) return s.media_seconds;
  const [a, b] = span(s, now);
  return (b - a) / 1000;
}

// 같은 방송(방송 ID)에서 나뉜 세션을 묶어 앞 줄에 "끊겨 재접속", 뒤 줄에 "이어 받음"을 단다
function pairMarks(sessions, now) {
  const groups = new Map();
  for (const s of sessions) if (s.group != null && s.source !== "past") { // 지난 부분은 끊긴 녹화가 아니다
    if (!groups.has(s.group)) groups.set(s.group, []);
    groups.get(s.group).push(s);
  }
  const marks = new Map();
  for (const list of groups.values()) {
    if (list.length < 2) continue;
    list.sort((a, b) => span(a, now)[0] - span(b, now)[0] || a.id - b.id);
    list.forEach((s, i) => marks.set(s.id, { before: i < list.length - 1, after: i > 0, last: i === list.length - 1, count: list.length }));
  }
  return marks;
}

function mergeStatusText(m) {
  if (!m) return "";
  const base = MERGE_LABELS[m.status] || m.status;
  if (m.status === "running" && m.progress > 0) return `${base} ${Math.round(m.progress * 100)}%`;
  if (m.status === "paused" && m.progress > 0) return `${base} (${Math.round(m.progress * 100)}%)`;
  if (m.status === "waiting" && m.detail) return m.detail;
  return base;
}

async function enqueueRun(s, sessionIds, allowGaps, triggerBtn, stripHost) {
  let check;
  try {
    check = await api("POST", "/api/merges/check", {
      platform: s.platform,
      channel_id: s.channel_id,
      live_id: s.live_id,
      session_ids: sessionIds || null,
      allow_gaps: Boolean(allowGaps),
    });
  } catch (e) { toast(e.message, true); return; }
  if (!check.eligible) { toast(check.reason || "합칠 수 없습니다", true); return; }
  let prompt = `나뉜 녹화 ${check.sessions.length}개를 하나로 합칠까요?`;
  if (allowGaps && check.warning) prompt = `${check.warning}. 빈틈을 포함해 하나로 합칠까요? (${check.sessions.length}조각)`;
  else if (check.warning) prompt = `${check.warning}. 그래도 하나로 합칠까요?`;
  if (!check.enough_space) prompt = `여유 공간이 부족할 수 있습니다(${bytes(check.free_bytes)} / 필요 ${bytes(check.required_bytes)}). 그래도 합칠까요?`;
  const host = stripHost || triggerBtn || $("session-list");
  const place = stripHost ? "append" : "after";
  if (!(await inlineConfirm(host, prompt, "합치기", { place, trigger: triggerBtn || host }))) return;
  const res = await act(() => api("POST", "/api/merges", {
    platform: s.platform,
    channel_id: s.channel_id,
    live_id: s.live_id,
    session_ids: check.sessions,
    allow_gaps: Boolean(allowGaps),
  }), "합치기 대기열에 넣었습니다");
  if (res) {
    if (s.group != null) groupCheckCache.delete(s.group);
    loadHistory();
  }
}

async function startMergeForSession(s) {
  return enqueueRun(s, null, false);
}

// 구간 띠 문구는 짧게 보이고, 전체 사유는 마우스를 올리면(title) 보인다
const BREAK_SHORT = [
  ["이미 합치기에 포함", "합친 구간"], ["코덱 전환", "코덱 전환"], ["다릅니다", "형식 다름"],
  ["길이를 읽을 수 없", "길이 모름"], ["시각 정보가 없", "시각 없음"], ["완전히 들어 있", "앞 조각에 포함"],
  ["녹화가 끝나지 않은", "녹화 중"], ["마무리가 끝나지 않은", "마무리 중"], ["마무리에 실패", "마무리 실패"],
  ["형식이 올바르지", "형식 오류"], ["MP4 파일만", "MP4 아님"], ["정보를 읽지 못", "읽기 실패"],
  ["2개 미만", "단독"], ["구간이 없", "합칠 구간 없음"],
];
function shortReason(reason) {
  const r = String(reason || "");
  for (const [key, label] of BREAK_SHORT) if (r.includes(key)) return label;
  return r.length > 12 ? `${r.slice(0, 12)}…` : r;
}
function shortSeconds(sec) {
  const t = Number(sec || 0);
  if (t < 60) return `${Number(t.toFixed(1))}초`;
  const s = Math.round(t), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}` : `${m}:${String(r).padStart(2, "0")}`;
}

function buildRunsStrip(firstSess, groupSessions, sig) {
  const wrap = el("div", { class: "merge-runs-strip" });
  const posMap = new Map(groupSessions.map((gs, idx) => [gs.id, idx + 1]));
  const byId = new Map(groupSessions.map((gs) => [gs.id, gs]));
  const hasMissing = (ids) => (ids || []).some((id) => (byId.get(id) || {}).file_exists === false);
  const cached = groupCheckCache.get(firstSess.group);
  if (!cached || cached.sig !== sig || Date.now() > cached.until) {
    wrap.append(el("span", { class: "muted", text: "구간 확인 중" }));
    if (!groupCheckPending.has(firstSess.group)) {
      groupCheckPending.add(firstSess.group);
      api("POST", "/api/merges/check", {
        platform: firstSess.platform,
        channel_id: firstSess.channel_id,
        live_id: firstSess.live_id,
      }).then((check) => {
        groupCheckCache.set(firstSess.group, { sig, check, until: check.held ? Date.now() + HELD_RECHECK_MS : Infinity });
      }).catch((e) => {
        groupCheckCache.set(firstSess.group, { sig, error: e.message || "구간 확인 실패" });
      }).finally(() => {
        groupCheckPending.delete(firstSess.group);
        if (currentView === "history" && !isInlineConfirmInside($("session-list"))) loadHistory(true);
      });
    }
    return wrap;
  }
  if (cached.error) {
    wrap.append(el("span", { class: "run-break hard", text: shortReason(cached.error), title: cached.error }));
    return wrap;
  }
  const check = cached.check || {};
  if (check.held) { // 지난 부분을 다 받을 때까지는 합치지 못한다
    wrap.append(el("span", { class: "run-break gap", text: "지난 부분을 받은 뒤 합칠 수 있음", title: check.reason }));
    return wrap;
  }
  const runs = check.runs || [];
  const ignoredMissing = (check.ignored_session_ids || []).some((id) => (byId.get(id) || {}).file_exists === false);
  if (!runs.length && (check.excluded || []).length) {
    const why = check.excluded[0].reason || "합칠 수 있는 구간이 없습니다";
    wrap.append(el("span", { class: "run-break hard", text: shortReason(why), title: why }));
    return wrap;
  }
  for (let i = 0; i < runs.length; i += 1) {
    if (i > 0) wrap.append(el("span", { class: "run-sep", text: "·" }));
    const run = runs[i];
    const nums = (run.session_ids || []).map((id) => posMap.get(id)).filter((n) => n != null);
    const rangeLabel = nums.length > 1 ? `조각 ${nums[0]}~${nums[nums.length - 1]}` : `조각 ${nums[0] ?? "?"}`;
    const itemWrap = el("span", { class: "run-item" });
    if (run.mergeable) {
      const missingRun = hasMissing(run.session_ids);
      itemWrap.append(el("span", { class: "run-chip", text: rangeLabel, title: `구간 ${run.index}` }));
      if (run.max_overlap_seconds > 0) {
        itemWrap.append(el("span", { class: "muted small", text: `겹침 ${shortSeconds(run.max_overlap_seconds)}`, title: "겹친 부분은 잘라 내고 합칩니다" }));
      }
      itemWrap.append(el("button", {
        type: "button",
        class: "btn small merge-btn",
        text: "합치기",
        disabled: missingRun,
        title: missingRun ? "파일이 없어 합칠 수 없습니다" : "이 구간을 하나로 합칩니다",
        onclick: (ev) => enqueueRun(firstSess, run.session_ids, false, ev.currentTarget, wrap),
      }));
    } else {
      itemWrap.append(el("span", { class: "run-chip muted", text: rangeLabel, title: run.auto_reason || "합칠 조각이 2개 미만입니다" }));
      if (ignoredMissing) {
        itemWrap.append(el("button", {
          type: "button",
          class: "btn small merge-btn",
          text: "합치기",
          disabled: true,
          title: "파일이 없어 합칠 수 없습니다",
        }));
      }
    }
    wrap.append(itemWrap);

    if (run.break_after) {
      if (run.break_after.bridgeable && runs[i + 1]) {
        const nextRun = runs[i + 1];
        const gapSec = shortSeconds(run.break_after.gap_seconds);
        const missingBridge = hasMissing(run.session_ids) || hasMissing(nextRun.session_ids);
        wrap.append(el("span", { class: "run-sep", text: "·" }));
        wrap.append(el("span", { class: "run-break gap", text: `빈틈 ${gapSec}`, title: run.break_after.reason || "" }));
        wrap.append(el("button", {
          type: "button",
          class: "btn small merge-gap-btn",
          text: "빈틈 두고 잇기",
          disabled: missingBridge,
          title: missingBridge ? "파일이 없어 잇기 할 수 없습니다" : "빈 부분을 그대로 둔 채 두 구간을 하나로 잇습니다",
          onclick: (ev) => enqueueRun(firstSess, [...run.session_ids, ...nextRun.session_ids], true, ev.currentTarget, wrap),
        }));
      } else {
        wrap.append(el("span", { class: "run-sep", text: "·" }));
        const brk = run.break_after;
        const label = brk.kind === "gap" ? `빈틈 ${shortSeconds(brk.gap_seconds)}` : shortReason(brk.reason);
        wrap.append(el("span", { class: "run-break hard", text: label, title: brk.reason }));
      }
    }
  }
  const broken = (check.excluded || []).filter((e) => e.kind === "broken");
  if (broken.length) {
    wrap.append(el("span", { class: "run-sep", text: "·" }));
    wrap.append(el("span", { class: "run-break hard", text: `제외 ${broken.length}(${shortReason(broken[0].reason)})`, title: broken.map((b) => b.reason).join("\n") }));
  }
  return wrap;
}

function endLabel(s) {
  if (s.source === "past") return "나중에 받음";
  return s.ended_at ? (END_LABELS[s.end_reason] || s.end_reason || "") : "녹화 중";
}

function barKind(s, marks) {
  if (!s.ended_at) return "live";
  return marks.has(s.id) ? "split" : "normal";
}

function sessionSummary(s, now) {
  const [a, b] = span(s, now);
  return `${s.channel_name || "지운 채널"} · ${s.title || "제목 없음"}\n시작 ${kstLabel(a, true)} · 끝 ${s.ended_at ? kstLabel(b, true) : "녹화 중"}\n길이 ${hms(sessionSeconds(s, now))} · ${endLabel(s)}`;
}

function goToSession(s, now) {
  const detail = $("tl-detail");
  detail.textContent = sessionSummary(s, now);
  detail.hidden = false;
  const row = document.getElementById(`sess-${s.id}`);
  if (row) {
    row.open = true;
    openRows.add(s.id);
    for (const other of document.querySelectorAll(".srow.focus")) other.classList.remove("focus");
    row.classList.add("focus");
    row.scrollIntoView({ block: "center", behavior: "smooth" });
  }
}

function timelineFor(name, sessions, rows, marks, now) {
  const block = el("div", { class: "tl-channel" }, el("h3", { text: name }));
  const axis = el("div", { class: "tl-row tl-axis", "aria-hidden": "true" }, el("span", { class: "tl-day" }),
    el("div", { class: "tl-track" }, ...["12시", "18시", "0시", "6시", "12시"].map((t, i) => {
      const tick = el("span", { class: "tl-tick", text: t });
      tick.style.left = `${i * 25}%`;
      return tick;
    })), el("span", { class: "tl-total" }));
  block.append(axis);
  for (const start of rows) {
    const end = start + DAY_MS;
    const track = el("div", { class: "tl-track" });
    let total = 0;
    for (const s of sessions) {
      const [a, b] = span(s, now);
      const lo = Math.max(a, start);
      const hi = Math.min(b, end);
      if (hi <= lo && !(a >= start && a < end)) continue;
      total += Math.max(0, hi - lo);
      const bar = el("button", { class: `tl-bar ${barKind(s, marks)}`, type: "button", title: sessionSummary(s, now),
        "aria-label": sessionSummary(s, now).replace(/\n/g, ", "), onclick: () => goToSession(s, now) });
      bar.style.left = `${((lo - start) / DAY_MS) * 100}%`;
      bar.style.width = `${(Math.max(0, hi - lo) / DAY_MS) * 100}%`;
      track.append(bar);
    }
    const day = el("span", { class: "tl-day", text: dayLabel(start) });
    const totalCell = el("span", { class: "tl-total", text: total ? hms(total / 1000) : "방송 없음" });
    if (!total) totalCell.classList.add("muted");
    block.append(el("div", { class: "tl-row" }, day, track, totalCell));
  }
  return block;
}

function sessionRow(s, marks, now, mergeBySession) {
  const [a] = span(s, now);
  const mark = marks.get(s.id);
  const merge = mergeBySession ? mergeBySession.get(s.id) : null;
  const tags = el("span", { class: "tags" });
  if (!s.ended_at) tags.append(el("span", { class: "tag live", text: "녹화 중" }));
  if (s.file_exists === false) tags.append(el("span", { class: "tag missing", text: "파일 없음" }));
  if (s.source === "past") tags.append(el("span", { class: "tag past", text: "지난 부분" }));
  if (mark && mark.after) tags.append(el("span", { class: "tag split", text: "이어 받음" }));
  if (mark && mark.before) tags.append(el("span", { class: "tag split", text: "끊겨 재접속" }));
  if (merge && MERGE_ACTIVE.has(merge.status)) {
    tags.append(el("span", { class: `tag merge ${merge.status === "paused" ? "paused" : ""}`, text: mergeStatusText(merge) }));
  }
  const summary = el("summary", {},
    el("span", { class: "s-time", text: kstLabel(a) }),
    el("span", { class: "s-title" }, el("span", { class: "s-ch", text: s.channel_name || "지운 채널" }),
      el("span", { class: "s-name", title: s.title || "", text: s.title || "제목 없음" })),
    el("span", { class: "s-len num", text: hms(sessionSeconds(s, now)) }),
    el("span", { class: "s-size num", text: s.bytes ? bytes(s.bytes) : "" }),
    el("span", { class: "s-end" }, endLabel(s), tags),
  );
  const finalText = FINAL_LABELS[s.finalize_status] || (s.ended_at ? "" : "녹화 중");
  const facts = [
    ["파일", s.file || "-"],
    ["주소 갱신", s.url_refreshes != null ? `${s.url_refreshes}회` : "-"],
    ["종료코드", s.exit_code != null ? String(s.exit_code) : "-"],
    ["마무리", finalText + (!viewOnly && s.finalize_detail ? ` · ${s.finalize_detail}` : "")],
  ];
  if (s.file_exists === false) {
    let fstate = "파일 없음";
    if (!viewOnly && s.archived_at) fstate = `아카이브로 옮김 (${kstLabel(Date.parse(s.archived_at))})`;
    else if (!viewOnly && s.deleted_in_app_at) fstate = `앱에서 지움 (${kstLabel(Date.parse(s.deleted_in_app_at))})`;
    else if (!viewOnly && s.file_missing_at) fstate = `파일 없음 (${kstLabel(Date.parse(s.file_missing_at))} 확인)`;
    facts.splice(1, 0, ["파일 상태", fstate]);
  }
  // 타임머신이 없는 플랫폼의 기록에는 수신 방식(타임머신·일반)을 내지 않는다
  if (s.timemachine !== false) facts.splice(1, 0, ["수신 방식", s.source === "timemachine" ? "타임머신" : s.source === "live" ? "일반" : s.source === "past" ? "지난 부분" : "-"]);
  // 이 파일에 받은 영상 코덱
  if (s.video_codec) facts.splice(1, 0, ["영상 코덱", { h264: "H.264", hevc: "HEVC", av1: "AV1", vp9: "VP9" }[s.video_codec] || s.video_codec]);
  if (!viewOnly && s.end_detail) facts.push(["종료 상세", s.end_detail]);
  if (!viewOnly && s.note) facts.push(["메모", s.note]);
  if (merge && merge.status !== "done") {
    facts.push(["합치기", mergeStatusText(merge) + (!viewOnly && merge.detail ? ` · ${merge.detail}` : "")]);
  }
  const dl = el("dl", { class: "s-facts" });
  for (const [k, v] of facts) dl.append(el("dt", { text: k }), el("dd", { text: v }));
  const rowCls = ["srow", s.finalize_status === "failed" || s.end_reason === "error" ? "bad" : "", s.file_exists === false ? "missing" : ""].filter(Boolean).join(" ");
  const row = el("details", { class: rowCls, id: `sess-${s.id}` }, summary, dl);
  if (!viewOnly && VIEWS.chat?.openSession && VIEWS.chat.canOpenSession?.(s)) {
    row.append(el("button", { type: "button", class: "btn", text: "이 방송의 채팅", onclick: () => VIEWS.chat.openSession(s.live_id) }));
  }
  if (openRows.has(s.id)) row.open = true;
  row.addEventListener("toggle", () => { if (row.open) openRows.add(s.id); else openRows.delete(s.id); });
  return row;
}

function mergedRow(merge, groupSessions, now) {
  const ordered = groupSessions.slice().sort((a, b) => span(a, now)[0] - span(b, now)[0] || a.id - b.id);
  const first = ordered[0];
  const [a] = span(first, now);
  const totalSec = merge.media_seconds || ordered.reduce((acc, s) => acc + sessionSeconds(s, now), 0);
  const tags = el("span", { class: "tags" }, el("span", { class: "tag merged", text: `합침 (${ordered.length}조각)` }));
  if (merge.file_exists === false) tags.append(el("span", { class: "tag missing", text: "파일 없음" }));
  const summary = el("summary", {},
    el("span", { class: "s-time", text: kstLabel(a) }),
    el("span", { class: "s-title" }, el("span", { class: "s-ch", text: first.channel_name || "지운 채널" }),
      el("span", { class: "s-name", title: first.title || "", text: first.title || "제목 없음" })),
    el("span", { class: "s-len num", text: hms(totalSec) }),
    el("span", { class: "s-size num", text: merge.bytes ? bytes(merge.bytes) : "" }),
    el("span", { class: "s-end" }, "합침", tags),
  );
  const facts = [
    ["합본 파일", merge.file || "-"],
    ["조각 수", `${ordered.length}개`],
    ["검증", merge.verified === true ? "통과" : merge.verified === false ? "실패" : "-"],
  ];
  if (merge.file_exists === false) {
    let fstate = "파일 없음";
    if (!viewOnly && merge.archived_at) fstate = `아카이브로 옮김 (${kstLabel(Date.parse(merge.archived_at))})`;
    else if (!viewOnly && merge.deleted_in_app_at) fstate = `앱에서 지움 (${kstLabel(Date.parse(merge.deleted_in_app_at))})`;
    else if (!viewOnly && merge.file_missing_at) fstate = `파일 없음 (${kstLabel(Date.parse(merge.file_missing_at))} 확인)`;
    facts.splice(1, 0, ["파일 상태", fstate]);
  }
  if (!viewOnly && merge.detail) facts.push(["상태", merge.detail]);
  const dl = el("dl", { class: "s-facts" });
  for (const [k, v] of facts) dl.append(el("dt", { text: k }), el("dd", { text: v }));
  const fragList = el("ul", { class: "merge-frags" }, ...ordered.map((s) => {
    const [sa] = span(s, now);
    return el("li", {},
      el("span", { class: "muted", text: kstLabel(sa) }),
      el("span", { text: ` · ${hms(sessionSeconds(s, now))}` }),
      s.bytes ? el("span", { text: ` · ${bytes(s.bytes)}` }) : null,
      el("span", { text: ` · ${s.file || "-"} (${endLabel(s)})` }),
    );
  }));
  const row = el("details", { class: `srow merged${merge.file_exists === false ? " missing" : ""}`, id: `merge-${merge.id}` }, summary, dl, fragList);
  if (openMerges.has(merge.id)) row.open = true;
  row.addEventListener("toggle", () => { if (row.open) openMerges.add(merge.id); else openMerges.delete(merge.id); });
  return row;
}

// ---- 주 이동 한계와 주 선택 ----
const WEEK_MS = TIMELINE_DAYS * DAY_MS;

// 가장 오래된 주의 번호. 그 주의 7줄 안에 설치한 날의 줄이 있다. 설치 시각을 모르면 이번 주만
function maxWeekOffset(now, earliest) {
  if (earliest == null || !Number.isFinite(earliest)) return 0;
  return Math.max(0, Math.floor((rowStartOf(now) - rowStartOf(earliest)) / WEEK_MS));
}

// 줄의 날짜(KST). 줄은 정오에 시작하므로 시작 시각의 날짜가 그 줄의 날짜다
function rowDate(start) {
  const { y, m } = kstParts(start);
  return { y, m };
}

// 그 달에 하루라도 걸친 주를 오래된 것부터. disabled는 설치 전이라 고를 수 없는 주다
function weeksOfMonth(year, month, now, earliest) {
  const newestRow = rowStartOf(now);
  const max = maxWeekOffset(now, earliest);
  const monthStart = Date.UTC(year, month - 1, 1) - KST_MS + NOON_MS; // 1일 줄의 시작
  const monthEnd = Date.UTC(year, month, 1) - KST_MS + NOON_MS; // 다음 달 1일 줄의 시작
  // 주(마지막 줄 last, 첫 줄 last-6일)가 달과 겹치려면 last >= 1일 줄, 첫 줄 <= 말일 줄. 줄 수로 센다
  const daysToMonthEnd = Math.round((newestRow - (monthEnd - DAY_MS)) / DAY_MS);
  const lo = Math.max(0, Math.ceil((daysToMonthEnd - (TIMELINE_DAYS - 1)) / TIMELINE_DAYS));
  const hi = Math.floor(Math.round((newestRow - monthStart) / DAY_MS) / TIMELINE_DAYS);
  const out = [];
  for (let offset = hi; offset >= lo; offset -= 1) {
    const last = newestRow - offset * WEEK_MS;
    out.push({ offset, from: last - (TIMELINE_DAYS - 1) * DAY_MS, to: last, disabled: offset > max });
  }
  return out;
}

function renderWeekList() {
  const now = Date.now();
  const year = Number($("week-year").value);
  const month = Number($("week-month").value);
  const weeks = weeksOfMonth(year, month, now, earliestMs);
  $("week-list").replaceChildren(...weeks.map((w, i) => {
    const b = el("button", { class: "btn week-item", type: "button", text: `${i + 1}주차 · ${dayLabel(w.from)} – ${dayLabel(w.to)}`,
      onclick: () => { weekOffset = w.offset; $("week-dialog").close(); loadHistory(); } });
    if (w.disabled) { b.disabled = true; b.title = "설치 전이라 기록이 없습니다."; }
    if (w.offset === weekOffset) b.setAttribute("aria-current", "true");
    return b;
  }));
  $("week-note").textContent = earliestMs == null ? "" : `${formatWhen(earliestMs, { time: false })}부터의 기록을 볼 수 있습니다.`;
}

// 고를 수 있는 달만 낸다. 첫 달은 설치한 날의 줄이 든 달, 끝 달은 오늘 줄의 달이다
function fillWeekMonths(keep) {
  const now = Date.now();
  const first = rowDate(earliestMs == null ? rowStartOf(now) : rowStartOf(earliestMs));
  const last = rowDate(rowStartOf(now));
  const year = Number($("week-year").value);
  const lo = year === first.y ? first.m : 1;
  const hi = year === last.y ? last.m : 12;
  const months = [];
  for (let m = lo; m <= hi; m += 1) months.push(el("option", { value: String(m), text: `${m}월` }));
  $("week-month").replaceChildren(...months);
  $("week-month").value = String(Math.min(hi, Math.max(lo, keep || hi)));
  renderWeekList();
}

function openWeekPicker() {
  const now = Date.now();
  const first = rowDate(earliestMs == null ? rowStartOf(now) : rowStartOf(earliestMs));
  const last = rowDate(rowStartOf(now));
  const shown = rowDate(rowStartOf(now) - weekOffset * WEEK_MS); // 지금 보는 주의 마지막 줄
  const years = [];
  for (let y = last.y; y >= first.y; y -= 1) years.push(el("option", { value: String(y), text: `${y}년` }));
  $("week-year").replaceChildren(...years);
  $("week-year").value = String(shown.y);
  fillWeekMonths(shown.m);
  $("week-dialog").showModal();
}

// 시각 칸의 너비는 고른 날짜·시각 모양에 따라 달라진다. 줄마다 따로 잡힌 너비 가운데 가장 넓은 것으로 모든 줄을 맞춘다
function fitTimeColumn() {
  const box = $("session-list");
  box.style.removeProperty("--s-time");
  let widest = 0;
  for (const cell of box.querySelectorAll(".s-time")) widest = Math.max(widest, cell.getBoundingClientRect().width);
  if (widest > 0) box.style.setProperty("--s-time", `${Math.ceil(widest)}px`);
}

async function cleanMissingRecords() {
  const btn = $("history-clean-missing");
  if (hasInlineConfirmFor(btn)) {
    activeInlineConfirm.okBtn.focus({ preventScroll: true });
    return;
  }
  let info;
  try {
    info = await api("GET", "/api/sessions/missing");
  } catch (e) { toast(e.message, true); return; }
  if (!info || !info.total) {
    toast("지울 수 있는 파일 없는 기록이 없습니다");
    return;
  }
  const msg = `파일이 없는 기록 ${info.total}건(녹화 ${info.sessions}건, 합치기 ${info.merges}건)을 지울까요?\n실제 파일은 건드리지 않으며 기록만 삭제됩니다.`;
  const host = (btn && btn.closest(".section-head")) || btn;
  if (!(await inlineConfirm(host, msg, "지우기", { danger: true, trigger: btn }))) return;
  const res = await act(() => api("POST", "/api/sessions/clean-missing"),
    (r) => `${r.deleted}건의 파일 없는 기록을 지웠습니다`);
  if (res) {
    groupCheckCache.clear();
    loadHistory();
  }
}

let historySeq = 0;

async function loadHistory(fromTick = false) {
  if (fromTick && (currentView !== "history" || isInlineConfirmInside($("session-list")))) return;
  const seq = ++historySeq;
  const cleanBtn = $("history-clean-missing");
  if (cleanBtn) cleanBtn.hidden = viewOnly;
  const now = Date.now();
  weekOffset = Math.min(weekOffset, maxWeekOffset(now, earliestMs));
  const newest = rowStartOf(now) - weekOffset * WEEK_MS;
  const rows = Array.from({ length: TIMELINE_DAYS }, (_, i) => newest - i * DAY_MS); // 최근 날이 위
  const from = rows[rows.length - 1];
  const to = newest + DAY_MS;
  // 되감기로 파일이 녹화 시작보다 앞선 구간을 담을 수 있어 하루씩 넓혀 받는다
  const query = `start=${encodeURIComponent(new Date(from - DAY_MS).toISOString())}&end=${encodeURIComponent(new Date(to + DAY_MS).toISOString())}`;
  let data;
  try {
    if (!channels.length) await fetchChannels().catch(() => null);
    data = await api("GET", (viewOnly ? "/api/view/sessions?" : "/api/sessions?") + query);
  } catch (e) { if (seq === historySeq) toast(e.message, true); return; }
  if (seq !== historySeq || (fromTick && (currentView !== "history" || isInlineConfirmInside($("session-list"))))) return;
  showDisk(data.disk);
  const earliest = Date.parse(data.earliest);
  earliestMs = Number.isFinite(earliest) ? earliest : null;
  if (weekOffset > maxWeekOffset(now, earliestMs)) { weekOffset = maxWeekOffset(now, earliestMs); return loadHistory(); }
  const sessions = data.sessions.filter((s) => { const [a, b] = span(s, now); return b >= from && a < to; });
  const marks = pairMarks(data.sessions, now);
  const doneBySession = new Map();
  const mergeBySession = new Map();
  for (const m of (data.merges || [])) {
    for (const sid of (m.session_ids || [])) {
      if (m.status === "done") {
        doneBySession.set(sid, m);
      } else {
        const prev = mergeBySession.get(sid);
        if (!prev || (!MERGE_ACTIVE.has(prev.status) && MERGE_ACTIVE.has(m.status))) {
          mergeBySession.set(sid, m);
        }
      }
    }
  }
  const groupAll = new Map();
  for (const s of data.sessions) {
    if (s.group != null) {
      if (!groupAll.has(s.group)) groupAll.set(s.group, []);
      groupAll.get(s.group).push(s);
    }
  }
  for (const arr of groupAll.values()) {
    arr.sort((a, b) => span(a, now)[0] - span(b, now)[0] || a.id - b.id);
  }
  $("tl-label").textContent = `${formatWhen(from, { time: false })} – ${formatWhen(newest, { time: false })}`;
  $("tl-prev").disabled = weekOffset >= maxWeekOffset(now, earliestMs); // 설치 전 주로는 가지 않는다
  $("tl-next").disabled = weekOffset === 0;
  // 채널마다 타임라인 하나. 등록 순서(ch)대로, 지운 채널의 기록은 끝에
  const names = new Map(channels.map((c, i) => [i + 1, c.name]));
  for (const s of sessions) if (!names.has(s.ch)) names.set(s.ch, s.channel_name || "지운 채널");
  const blocks = [...names.entries()].sort((x, y) => (x[0] || 1e9) - (y[0] || 1e9))
    .map(([ch, name]) => timelineFor(name, sessions.filter((s) => s.ch === ch), rows, marks, now));
  $("timeline").replaceChildren(...(blocks.length ? blocks : [el("p", { class: "muted", text: "등록한 채널이 없습니다." })]));
  const list = sessions.slice().sort((x, y) => span(y, now)[0] - span(x, now)[0] || y.id - x.id);
  const seenMerged = new Set();
  const seenGroupStrip = new Set();
  const rowNodes = [];
  for (const s of list) {
    const doneM = doneBySession.get(s.id);
    if (doneM) {
      if (seenMerged.has(doneM.id)) continue;
      seenMerged.add(doneM.id);
      const grpSessions = (s.group != null && groupAll.get(s.group)) || [s];
      const matched = grpSessions.filter((gs) => (doneM.session_ids || []).includes(gs.id));
      rowNodes.push(mergedRow(doneM, matched.length ? matched : [s], now));
      continue;
    }
    if (!viewOnly && s.group != null && !seenGroupStrip.has(s.group)) {
      const grpSessions = groupAll.get(s.group) || [];
      const unmerged = grpSessions.filter((gs) => !doneBySession.has(gs.id));
      const allIdle = unmerged.every((gs) => {
        const m = mergeBySession.get(gs.id);
        return !m || !MERGE_ACTIVE.has(m.status);
      });
      if (grpSessions.length >= 2 && unmerged.length >= 2 && allIdle) {
        seenGroupStrip.add(s.group);
        const sig = grpSessions.map((gs) => `${gs.id}:${gs.ended_at ? 1 : 0}:${gs.finalize_status || ""}:${gs.file_exists === false ? "M" : "E"}:${doneBySession.has(gs.id) ? "D" : ""}`).join(",");
        rowNodes.push(buildRunsStrip(grpSessions[0], grpSessions, sig));
      }
    }
    rowNodes.push(sessionRow(s, marks, now, mergeBySession));
  }
  $("session-list").replaceChildren(...(rowNodes.length ? rowNodes : [el("p", { class: "empty", text: "이 기간에는 녹화 기록이 없습니다." })]));
  fitTimeColumn();
}

function bindHistoryCommon() {
  $("tl-prev").addEventListener("click", () => { if (weekOffset < maxWeekOffset(Date.now(), earliestMs)) { weekOffset += 1; loadHistory(); } });
  $("tl-pick").addEventListener("click", openWeekPicker);
  $("week-year").addEventListener("change", () => fillWeekMonths());
  $("week-month").addEventListener("change", renderWeekList);
  $("week-cancel").addEventListener("click", () => $("week-dialog").close());
  $("tl-next").addEventListener("click", () => { if (weekOffset > 0) { weekOffset -= 1; loadHistory(); } });
  if ($("history-clean-missing")) $("history-clean-missing").addEventListener("click", cleanMissingRecords);
}

registerView("history", {
  load: () => {
    if (!viewOnly && $("merge-fragments-panel") && !$("view-files")) {
      import(lrUrl("/static/views/fragments.js"))
        .then(({ showFragmentCleanup }) => showFragmentCleanup($("view-history")))
        .catch((e) => toast(e.message, true));
    }
    return loadHistory(false);
  },
  tick: () => loadHistory(true), bindCommon: bindHistoryCommon, ownsDisk: true,
});
