"use strict";
// downloads 확장의 화면: 다시보기·클립 탭의 주소로 받기와 작업, 위쪽 안내·배지, 설정의 "다시보기" 하위 탭.
// 뼈대(app.js)·설정 화면(settings.js)의 공개 함수(registerView·registerBackground·registerSettingsPart)를 쓴다.
// 다른 받기 방식(replay 확장의 채널 목록)은 registerDownloadsMode로 이 화면에 붙는다.


// ---- 다시보기 ----
let analysis = null;
let openLog = null; // 펼친 작업 줄
const JOB_LABELS = {
  queued: "대기", running: "진행 중", cancelling: "취소 중", finalizing: "검증 중", completed: "완료",
  failed: "실패", cancelled: "취소", interrupted: "중단", paused: "일시정지",
};
const STAGE_LABELS = { analyzing: "주소 확인", downloading: "받는 중", validating: "검증", finalizing: "마무리" };
// 일시정지한 작업의 이름(멈춘 이유별)
const PAUSE_LABELS = { user: "일시정지", global: "전체 정지", window: "시간대 밖", recording: "녹화 중 멈춤", space: "공간 부족", queue: "재개 대기", extension: "확장 꺼짐" };
let replayGate = null; // 지금의 입장 상태(/api/replay/status의 admission)

// ---- 단추 아이콘(24×24 SVG, 글자 색을 따른다). 작업 줄·영상 줄의 단추는 아이콘만 두고 이름은 접근성 이름과 풍선 도움말로 ----
const DL_STROKE = { stroke: "currentColor", "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round", fill: "none" };
const DL_ICONS = {
  pause: [["rect", { x: "6.5", y: "5", width: "3.5", height: "14", rx: "1", fill: "currentColor" }],
    ["rect", { x: "14", y: "5", width: "3.5", height: "14", rx: "1", fill: "currentColor" }]],
  // 재개(이어받기): 끊긴 원(받다 멈춘 진행)과 아래 화살표. 재생 단추(▶)로 보이지 않게 한다
  resume: [["path", { d: "M12 3.5a8.5 8.5 0 1 1-7.36 4.25", ...DL_STROKE }], ["path", { d: "M12 8v7.6M8.7 12.4 12 15.7l3.3-3.3", ...DL_STROKE }]],
  cancel: [["path", { d: "M6 6l12 12M18 6L6 18", ...DL_STROKE, "stroke-width": "2.2" }]],
  retry: [["path", { d: "M4.5 12a7.5 7.5 0 1 0 2.2-5.3M4.5 4v4.2h4.2", ...DL_STROKE }]],
  remove: [["path", { d: "M4.5 7h15M9.5 7V4.8h5V7M6.5 7l.9 12.2a1 1 0 0 0 1 .8h7.2a1 1 0 0 0 1-.8L17.5 7M10.3 10.5v6M13.7 10.5v6", ...DL_STROKE, "stroke-width": "1.8" }]],
  download: [["path", { d: "M12 4v11M7 10.5l5 5 5-5M5 19.5h14", ...DL_STROKE }]],
  options: [["path", { d: "M5 7h9M18 7h1M5 17h3M12 17h7", ...DL_STROKE }], ["circle", { cx: "16", cy: "7", r: "2.2", ...DL_STROKE }],
    ["circle", { cx: "10", cy: "17", r: "2.2", ...DL_STROKE }]],
};

// SVG 요소를 createElementNS로 직접 만든다(HTML 문자열을 넣지 않는다)
function dlIcon(name) {
  const NS = "http://www.w3.org/2000/svg";
  const make = (tag, attrs) => { const node = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v); return node; };
  const svg = make("svg", { class: "dl-icon", viewBox: "0 0 24 24", "aria-hidden": "true", focusable: "false" });
  for (const [tag, attrs] of DL_ICONS[name]) svg.append(make(tag, attrs));
  return svg;
}

// 아이콘 단추: 이름은 aria-label과 풍선 도움말(data-tip)로. tone: ""·"danger"·"ghost danger"·"primary"
function iconButton(icon, label, tone, onclick, action) {
  return el("button", { class: `ico-btn ${tone || ""}`.trim(), type: "button", "aria-label": label, dataset: { tip: label, action: action || icon }, onclick }, dlIcon(icon));
}

async function loadReplayState() {
  const st = await act(() => api("GET", "/api/replay/status"));
  if (!st) return null;
  $("replay-state").textContent = st.error ? st.error
    : `저장 폴더 ${st.folder} · 연결 ${st.connections}개`;
  showReplayBadge(st.active);
  showAdmission(st);
  return st;
}

// 위쪽 안내: 새 다운로드를 시작하지 않는 이유와 전체 일시정지 스위치
function admissionText(gate) {
  if (!gate || gate.open) return "";
  if (gate.reason === "global") return "전체 일시정지 중입니다. 받던 작업은 부분 파일을 남겼고, 전체 재개를 누르면 대기열 순서대로 이어받습니다.";
  if (gate.reason === "space") return `다시보기 폴더의 여유 공간이 설정한 최소 여유 공간${gate.space_need ? `과 받는 데 더 들 공간(${bytes(gate.space_need)})의 합` : ""}보다 적어 다운로드를 멈췄습니다. 공간이 생기면 다시 받습니다.`;
  if (gate.reason === "recording" && gate.others_recording) return "다른 플랫폼이 녹화 중이라 다운로드를 멈췄습니다. 녹화와 마무리가 모두 끝나면 다시 받습니다.";
  if (gate.reason === "recording") return `실시간 녹화 중이라 다운로드를 멈췄습니다(녹화 ${gate.recording}·마무리 ${gate.finalizing}). 녹화와 마무리가 모두 끝나면 다시 받습니다.`;
  if (gate.reason === "window") {
    if (gate.error) return `시간대 규칙을 읽지 못해 다운로드를 멈췄습니다: ${gate.error}`;
    const next = gate.next_open_at ? ` ${seoulClock(gate.next_open_at)}에 다시 시작합니다.` : "";
    const finish = gate.end_action === "finish" ? " 받던 작업은 끝까지 받습니다." : "";
    return `다운로드 시간대 밖입니다.${next}${finish}`;
  }
  return gate.reason_label || "";
}

function showAdmission(st) {
  replayGate = st.admission || null;
  const text = admissionText(replayGate);
  $("replay-admission").textContent = text;
  $("replay-admission").hidden = !text;
  const paused = Boolean(replayGate && replayGate.paused);
  const button = $("replay-pause-all");
  $("replay-pause-all-label").textContent = paused ? "전체 재개" : "전체 일시정지"; // 아이콘은 aria-pressed로 바뀐다(CSS)
  button.setAttribute("aria-pressed", String(paused));
}

async function togglePauseAll() {
  const paused = Boolean(replayGate && replayGate.paused);
  const st = await act(() => api("PUT", "/api/replay/control", { paused: !paused }),
    paused ? "대기열 순서대로 다시 받습니다" : "받던 작업은 부분 파일을 남기고 멈춥니다");
  if (st) { showAdmission(st); showReplayBadge(st.active); loadJobs(); }
}

// 다시보기 탭에 대기·진행 중인 작업 수(취소 단추도 같은 기준을 따른다)
function showReplayBadge(count) {
  const badge = $("replay-badge");
  badge.textContent = count ? String(count) : "";
  badge.hidden = !count;
  const cancelAll = $("jobs-cancel-all");
  if (cancelAll) cancelAll.disabled = !count;
}

// 분석 결과와 작업 줄에 보이는 종류 이름(켜진 종류의 이름, 모르면 종류 값)
function kindTitle(kind) {
  const found = downloadKinds.find((k) => k.kind === (kind || "video"));
  return found ? found.title : (kind || "");
}

function videoCard(item, index) {
  const pick = el("input", { type: "checkbox", "aria-label": "받기 선택" });
  pick.checked = !item.error;
  pick.disabled = Boolean(item.error);
  const thumb = item.thumbnail ? el("img", { src: item.thumbnail, alt: "", loading: "lazy", referrerpolicy: "no-referrer" })
    : el("div", { class: "thumb-empty" });
  const info = el("div", {},
    el("div", { class: "card-title" }, pick, el("strong", { text: item.title || item.url })),
    el("div", { class: "card-meta", text: [item.channel, item.open_date, item.duration_seconds ? hms(item.duration_seconds) : "",
      kindTitle(item.kind), item.mode === "hls" && (item.kind || "video") === "video" ? "빠른 다시보기" : ""].filter(Boolean).join(" · ") }),
    el("div", { class: "card-meta", text: item.url }));
  if (item.error) {
    info.append(el("div", { class: "card-error", text: item.error }));
  } else {
    const quality = el("select", { "aria-label": "화질" }, ...item.qualities.map((q) => el("option", { value: q.id, text: q.label })));
    const opts = el("div", { class: "opts" }, el("label", {}, "화질", quality));
    let section = null;
    if (item.supports.section) {
      section = el("input", { type: "text", placeholder: "00:00:00~00:10:00", "aria-label": "구간", spellcheck: "false" });
      opts.append(el("label", {}, "구간(비우면 전체)", section));
    } else {
      opts.append(el("span", { class: "muted", text: "이 영상은 전체만 받습니다" }));
    }
    info.append(opts);
    item._ui = { pick, quality, section };
  }
  return el("article", { class: "card video-card", dataset: { index: String(index) } }, el("div", { class: "video" }, thumb, info));
}

function showAnalysis(result) {
  analysis = result;
  const box = $("analysis");
  if (!result || !result.items.length) { box.replaceChildren(); $("enqueue-row").hidden = true; return; }
  box.replaceChildren(...result.items.map(videoCard));
  $("enqueue-row").hidden = !result.items.some((i) => !i.error);
}

let analyzeSeq = 0;
const ANALYZE_WAIT_SECONDS = 210; // 서버 분석 제한 시간(180초)보다 길게 기다린다

async function runAnalysis(event) {
  event.preventDefault();
  const urls = lines(event.target.urls.value);
  if (!urls.length) { toast("주소를 입력하십시오", true); return; }
  const seq = ++analyzeSeq;
  $("analyze-result").textContent = "분석 중…";
  showAnalysis(null);
  const started = await act(() => api("POST", "/api/replay/analyze", { urls }));
  if (seq !== analyzeSeq) return;
  if (!started) { $("analyze-result").textContent = ""; return; }
  for (let i = 0; i < ANALYZE_WAIT_SECONDS; i += 1) {
    await new Promise((r) => setTimeout(r, 1000));
    if (seq !== analyzeSeq) return;
    const res = await act(() => api("GET", `/api/replay/analyses/${started.id}`));
    if (seq !== analyzeSeq) return;
    if (!res) {
      $("analyze-result").textContent = "분석 상태를 확인하지 못했습니다. 다시 시도해 주십시오.";
      return;
    }
    if (res.status === "completed") {
      $("analyze-result").textContent = `${res.items.length}개 분석`;
      showAnalysis(res);
      return;
    }
    if (res.status === "failed" || res.status === "interrupted") {
      $("analyze-result").textContent = res.error || "분석하지 못했습니다";
      return;
    }
  }
  if (seq === analyzeSeq) {
    $("analyze-result").textContent = "분석이 제시간에 끝나지 않았습니다. 잠시 뒤 다시 시도해 주십시오.";
  }
}

// 중복 거부(409)면 제목을 보이고 확인을 받은 뒤 확인 표시를 붙여 다시 보낸다
async function withDuplicateConfirm(send, okMessage, opts) {
  const { anchor = $("enqueue-row"), trigger = $("enqueue") } = opts || {};
  try {
    const result = await send(false);
    toast(okMessage(result));
    return result;
  } catch (e) {
    const titles = e.data && e.data.duplicates;
    if (e.status !== 409 || !titles) { toast(e.message, true); return null; }
    const msg = `이미 받았거나 대기·진행 중인 영상이 있습니다.\n\n${titles.join("\n")}\n\n그래도 넣을까요?`;
    if (!(await inlineConfirm(anchor, msg, "계속 넣기", { trigger }))) return null;
    return act(() => send(true), okMessage);
  }
}

async function enqueueSelected() {
  if (!analysis) return;
  const items = [];
  for (const item of analysis.items) {
    if (!item._ui || !item._ui.pick.checked) continue;
    const section = item._ui.section ? item._ui.section.value.trim() : "";
    items.push({ url: item.url, quality: item._ui.quality.value, ...(section ? { section } : {}) });
  }
  if (!items.length) { toast("받을 영상을 고르십시오", true); return; }
  const key = Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, "0")).join("");
  const res = await withDuplicateConfirm(
    (confirmed) => api("POST", "/api/replay/jobs", { analysis_id: analysis.id, items, key, ...(confirmed ? { confirm: true } : {}) }),
    (r) => `${r.jobs.length}개를 대기열에 넣었습니다`,
    { anchor: $("enqueue-row"), trigger: $("enqueue") },
  );
  if (res) { loadJobs(); loadReplayState(); }
}

async function removeUnfinishedJobs() {
  const btn = $("jobs-remove-unfinished");
  const ok = await inlineConfirm(btn.closest(".jobs-bar") || btn,
    "실패·취소·중단한 작업의 내역을 모두 지울까요? 받은 영상 파일은 그대로 둡니다.",
    "내역 지우기", { trigger: btn });
  if (!ok) return;
  const res = await act(() => api("POST", "/api/replay/jobs/remove-unfinished"), (r) => `${r.removed}개의 내역을 지웠습니다`);
  if (res) { loadJobs(); loadReplayState(); }
}

async function cancelAllJobs() {
  const btn = $("jobs-cancel-all");
  if (hasInlineConfirmFor(btn)) {
    activeInlineConfirm.okBtn.focus({ preventScroll: true });
    return;
  }
  const st = await act(() => api("GET", "/api/replay/status"));
  if (!st || !st.active) { toast("대기·진행 중인 작업이 없습니다"); return; }
  // 일시정지한 작업은 넣지 않는다(부분 파일이 실수로 지워지지 않게)
  const paused = st.paused_jobs ? ` 일시정지한 ${st.paused_jobs}개는 그대로 둡니다.` : "";
  const ok = await inlineConfirm(btn.closest(".jobs-bar") || btn,
    `대기·진행 중인 작업 ${st.active}개를 모두 취소할까요?${paused}`,
    "모두 취소", { danger: true, trigger: btn });
  if (!ok) return;
  const res = await act(() => api("POST", "/api/replay/cancel-active"), (r) => `${r.cancelled}개를 취소했습니다`);
  if (res) { loadJobs(); loadReplayState(); }
}

// 멈춘 이유(줄 상세와 진행 칸의 한 줄)
const PAUSE_REASONS = { user: "사용자", global: "전체 일시정지", window: "시간대 밖", recording: "실시간 녹화 중", space: "여유 공간 부족", extension: "확장 꺼짐" };

function jobStatusClass(job) {
  if (job.status === "completed") return "ok";
  if (job.status === "failed") return "bad";
  return ["running", "finalizing", "cancelling", "paused"].includes(job.status) ? "warn" : "";
}

// 진행 칸 아래 한 줄: 받는 중이면 양·속도·남은 시간, 멈췄으면 이유, 실패면 오류. 모두 보려면 줄을 펼친다.
// 대기 줄마다 같은 "기다리는 이유"를 되풀이하지 않는다(위쪽 안내에 한 번 보인다)
// 재개했지만 입장이 닫혀 기다리는 이유. 녹화·여유 공간·전체 정지는 지금의 입장 상태만 쓴다
// (풀린 뒤 차례를 기다리는 작업에 지난 이유를 남기지 않는다). 시간대는 채널마다 달라 재개할 때 잰 이유를 쓴다
function resumeWait(job) {
  if (job.status !== "paused" || job.pause_reason !== "queue") return null;
  const live = replayGate && !replayGate.open && replayGate.reason !== "window" ? replayGate.reason : null;
  const wait = live || (job.resume_wait === "window" ? "window" : null);
  return wait && PAUSE_REASONS[wait] ? wait : null;
}

// 작업 줄의 짧은 문구(상태 칸이 이미 "재개 대기"라 이유와 결과만). 긴 문장은 줄을 펼치면 보인다
const RESUME_WAIT_SHORT = { recording: "녹화 끝나면 이어받음", window: "시간대 열리면 이어받음", space: "공간 생기면 이어받음", global: "전체 재개 때 이어받음" };

function jobNote(job) {
  const paused = job.status === "paused";
  if (job.blocked) return job.blocked; // 꺼진 확장의 작업
  if (job.error && ["failed", "interrupted", "cancelled"].includes(job.status)) return job.error;
  const wait = resumeWait(job);
  if (wait) {
    return [RESUME_WAIT_SHORT[wait], job.partial_bytes ? `부분 파일 ${bytes(job.partial_bytes)}` : ""].filter(Boolean).join(" · ");
  }
  if (paused && job.pause_reason !== "queue") {
    return [`멈춘 이유: ${PAUSE_REASONS[job.pause_reason] || job.pause_reason}`, job.partial_bytes ? `부분 파일 ${bytes(job.partial_bytes)}` : ""].filter(Boolean).join(" · ");
  }
  const progress = job.progress == null ? null : Math.max(0, Math.min(100, job.progress));
  const amount = job.downloaded_bytes ? (job.total_bytes ? `${bytes(job.downloaded_bytes)} / ${bytes(job.total_bytes)}` : bytes(job.downloaded_bytes)) : "";
  const running = job.status === "running";
  // 전송 속도와 남은 시간(모르면 비운다)
  return [progress == null ? "" : `${progress.toFixed(1)}%`, amount,
    running && job.speed_bps ? `${bytes(job.speed_bps)}/s` : "", running && job.eta_seconds != null ? `남은 ${hms(job.eta_seconds)}` : "",
    job.attempt > 1 ? `${job.attempt}번째 시도` : ""].filter(Boolean).join(" · ");
}

function jobActions(job) {
  const paused = job.status === "paused";
  const running = job.status === "running";
  const actions = el("div", { class: "actions" });
  const refresh = () => { loadJobs(); loadReplayState(); };
  // 아이콘만 둔다. 취소·지우기는 빨간 아이콘, 내려받기는 파란 채움 아이콘
  if (job.status === "queued" || (running && job.stage !== "validating")) {
    actions.append(iconButton("pause", "일시정지", "", () => act(() => api("POST", `/api/replay/jobs/${job.id}/pause`), "일시정지했습니다").then(refresh)));
  }
  if (paused) {
    actions.append(iconButton("resume", "재개(이어받기)", "", () => act(() => api("POST", `/api/replay/jobs/${job.id}/resume`), (r) => (r && r.notice) || "대기열 순서대로 이어받습니다").then(refresh)));
  }
  if (["queued", "running", "finalizing", "paused"].includes(job.status)) {
    actions.append(iconButton("cancel", "취소", "danger", () => act(() => api("POST", `/api/replay/jobs/${job.id}/cancel`), paused ? "취소하고 부분 파일을 지웠습니다" : "취소했습니다").then(refresh)));
  }
  if (["failed", "cancelled", "interrupted"].includes(job.status)) {
    actions.append(iconButton("retry", "재시도", "", () => act(() => api("POST", `/api/replay/jobs/${job.id}/retry`), "다시 대기열에 넣었습니다").then(refresh)));
    actions.append(iconButton("remove", "내역 지우기", "ghost danger", () => act(() => api("DELETE", `/api/replay/jobs/${job.id}`), "내역을 지웠습니다").then(refresh)));
  }
  if (job.can_download) {
    actions.append(el("a", { class: "ico-btn primary", href: lrUrl(`/api/replay/jobs/${job.id}/file`), "aria-label": "내려받기", dataset: { tip: "내려받기", action: "download" } }, dlIcon("download")));
  }
  return actions;
}

// 줄을 펼치면 보이는 상세: 종류·주소·단계·파일 이름·시도·멈춘 이유·부분 파일·이어받기 기록과 작업 로그
function jobDetail(job) {
  const paused = job.status === "paused";
  const stage = job.status === "running" ? (STAGE_LABELS[job.stage] || "") : "";
  const pairs = [
    ["종류", kindTitle(job.kind)], ["주소", job.url], ["파일 이름", job.filename],
    ["화질·구간", [job.quality_label || job.quality, job.section || "전체"].filter(Boolean).join(" · ")],
    ["단계", stage], ["오류", job.error], ["확장", job.blocked],
    ["멈춘 이유", paused && job.pause_reason !== "queue" ? (PAUSE_REASONS[job.pause_reason] || job.pause_reason) : ""],
    ["재개 대기", resumeWait(job) ? `${PAUSE_REASONS[resumeWait(job)]} · 풀리면 자동으로 이어받습니다` : ""],
    ["부분 파일", paused && job.partial_bytes ? bytes(job.partial_bytes) : ""],
    ["이어받기", job.resume_note], ["시도", job.attempt > 1 ? `${job.attempt}번째` : ""],
  ].filter(([, v]) => v);
  const dl = el("dl", { class: "job-kv" });
  for (const [k, v] of pairs) dl.append(el("dt", { text: k }), el("dd", { text: v }));
  const log = el("div", { class: "log job-log", role: "log", "aria-label": "작업 로그", tabindex: "0",
    text: jobLogCache.id === job.id ? jobLogCache.text : "로그를 읽는 중…" });
  return el("tr", { class: "job-detail", dataset: { detail: job.id } }, el("td", { colspan: "5" }, dl, log));
}

function jobRow(job) {
  const status = job.status === "paused" ? (PAUSE_LABELS[job.pause_reason] || JOB_LABELS.paused) : (JOB_LABELS[job.status] || job.status);
  const open = openLog === job.id;
  const progress = job.progress == null ? null : Math.max(0, Math.min(100, job.progress));
  const bar = el("div", { class: "bar" }, el("span", {}));
  bar.firstChild.style.width = `${progress || 0}%`;
  const name = job.filename || job.title || job.url;
  const toggle = el("button", { class: "job-toggle", type: "button", "aria-expanded": String(open), title: `${name}\n${[kindTitle(job.kind), job.url].filter(Boolean).join(" · ")}`,
    onclick: () => toggleJob(job.id) }, el("span", { class: "job-name", text: name }));
  const quality = [job.quality_label || job.quality, job.section || "전체"].join(" · ");
  const tr = el("tr", { class: `job-row${open ? " open" : ""}`, dataset: { job: job.id, status: job.status } },
    el("td", { class: "file" }, toggle),
    el("td", { class: "jq", text: quality, title: quality }),
    el("td", {}, el("span", { class: `badge ${jobStatusClass(job)}`, text: status })),
    el("td", { class: "num" }, bar, el("div", { class: "muted job-note", text: jobNote(job), title: jobNote(job) })),
    el("td", {}, jobActions(job)));
  // 줄의 빈 곳을 눌러도 펼친다(단추·링크는 제 일을 한다)
  tr.addEventListener("click", (ev) => { if (!ev.target.closest("button, a, input, select")) toggleJob(job.id); });
  return open ? [tr, jobDetail(job)] : [tr];
}

let jobFilter = "attention"; // 확인 필요가 기본이다
const jobLogCache = { id: null, text: "" };

function toggleJob(id) {
  openLog = openLog === id ? null : id;
  if (openLog !== jobLogCache.id) { jobLogCache.id = null; jobLogCache.text = ""; }
  loadJobs();
}

let jobsSeq = 0;

async function loadJobs() {
  const seq = ++jobsSeq;
  const filter = jobFilter;
  const data = await act(() => api("GET", `/api/replay/jobs?status=${filter}`));
  if (seq !== jobsSeq || filter !== jobFilter || !data) return;
  for (const span of document.querySelectorAll("[data-count]")) span.textContent = `(${data.counts[span.dataset.count] || 0})`;
  // 작업 서브탭의 배지: 확인 필요(대기·진행·실패) 수
  const attention = data.counts.attention || 0;
  $("replay-jobs-count").textContent = attention ? String(attention) : "";
  $("replay-jobs-count").hidden = !attention;
  $("jobs-remove-unfinished").disabled = !data.counts.failed;
  if (openLog && !data.jobs.some((j) => j.id === openLog)) openLog = null; // 펼친 작업이 이 거르기에서 빠졌다
  const before = document.querySelector("#jobs-body .job-log");
  const stick = !before || before.scrollTop + before.clientHeight >= before.scrollHeight - 4;
  $("jobs-body").replaceChildren(...(data.jobs.length ? data.jobs.flatMap(jobRow)
    : [el("tr", {}, el("td", { colspan: "5", class: "muted", text: "작업이 없습니다." }))]));
  if (openLog) showLog(openLog, stick);
}

async function showLog(id, stick) {
  const data = await act(() => api("GET", `/api/replay/jobs/${id}/logs`));
  if (!data || openLog !== id) return;
  jobLogCache.id = id;
  jobLogCache.text = data.logs.map((e) => `${formatWhen(e.at, { seconds: true })}  ${e.message}`).join("\n") || "로그가 없습니다.";
  const box = document.querySelector(`#jobs-body tr[data-detail="${CSS.escape(id)}"] .job-log`);
  if (!box) return;
  box.textContent = jobLogCache.text;
  if (stick) box.scrollTop = box.scrollHeight;
}

// ---- 안쪽 서브탭: 채널 목록 | 주소로 받기 | 작업. 주소는 #replay/list·#replay/url·#replay/jobs ----
const REPLAY_PANES = ["list", "url", "jobs"];
let replayPaneNow = null; // 지금 보이는 칸
let replayPaneWanted = null; // 주소(#replay/…)로 고른 칸. 채널 목록 공급자를 받기 전에 정할 수 있다

function replayPaneTab(name) {
  return $(`replay-mode-${name}`);
}

function replayPanes() {
  return REPLAY_PANES.filter((name) => { const tab = replayPaneTab(name); return tab && !tab.hidden; });
}

// opts.push: 사용자가 바꾼 것이면 방문 기록에 남긴다. opts.focus: 키보드로 옮기면 그 탭에 초점을 준다
function replayMode(mode, opts = {}) {
  const panes = replayPanes();
  if (!panes.includes(mode)) mode = panes.includes("list") ? "list" : "url"; // 공급자가 없으면 목록 보기는 없다
  const changed = mode !== replayPaneNow;
  if (changed) cancelInlineConfirm();
  replayPaneNow = mode;
  for (const name of REPLAY_PANES) {
    const tab = replayPaneTab(name);
    if (tab) { tab.setAttribute("aria-selected", String(name === mode)); tab.setAttribute("tabindex", name === mode ? "0" : "-1"); }
    const pane = $(`replay-${name}-pane`);
    if (pane) pane.hidden = name !== mode;
  }
  if (opts.focus) replayPaneTab(mode).focus();
  if (changed && opts.push && currentView === "replay") history.pushState(null, "", location.pathname + `#replay/${mode}`);
  else if (currentView === "replay") history.replaceState(null, "", location.pathname + `#replay/${mode}`);
}

function bindReplayPanes() {
  for (const name of REPLAY_PANES) {
    const tab = replayPaneTab(name);
    if (tab) tab.addEventListener("click", () => { replayPaneWanted = name; replayMode(name, { push: true }); });
  }
  $("replay-subtabs").addEventListener("keydown", (event) => {
    const panes = replayPanes();
    const i = Math.max(0, panes.indexOf(replayPaneNow));
    const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: panes.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    replayPaneWanted = panes[(next + panes.length) % panes.length];
    replayMode(replayPaneWanted, { push: true, focus: true });
  });
}

// ---- 작업 종류: 켜진 확장이 등록한 종류에 따라 탭·제목·주소 칸을 맞춘다 ----
const DOWNLOAD_MODES = []; // 다른 받기 방식(replay 확장의 채널 목록)
let downloadKinds = [];

function registerDownloadsMode(mode) {
  DOWNLOAD_MODES.push(mode);
}

function downloadsTitle() {
  // 켜진 작업 종류가 하나면 그 이름, 둘 이상이거나 없으면 "다운로드"
  return downloadKinds.length === 1 ? downloadKinds[0].title : "다운로드";
}

function showKinds() {
  const title = downloadsTitle();
  $("replay-tab-label").textContent = title;
  $("replay-title").textContent = title;
  const subtab = $("stab-replay"); // 설정의 하위 탭 이름도 같은 규칙이다
  if (subtab) subtab.textContent = title;
  const heading = $("settings-replay-title");
  if (heading) heading.textContent = title;
  // 종류 이름에 플랫폼 이름이 이미 들어 있으면(예: "씨미 다시보기") 다시 붙이지 않는다
  const names = downloadKinds.map((k) => { const p = platformOf(k.platform); return `${p && !k.title.includes(p.name) ? `${p.name} ` : ""}${k.title}`; });
  $("analyze-label").textContent = `${names.join("·") || "영상"} 주소(한 줄에 하나, 10개까지)`;
  // 주소 칸 하나. 붙여 넣은 주소로 종류를 알아본다. 예시는 켜진 종류의 것을 모두 보인다
  $("analyze-form").urls.placeholder = downloadKinds.map((k) => k.example).filter(Boolean).join("\n");
}

let downloadKindsLoaded = false;
let downloadKindsPromise = null;

function loadDownloadKinds() {
  if (downloadKindsPromise) return downloadKindsPromise;
  downloadKindsPromise = (async () => {
    try {
      const info = await api("GET", "/api/replay/kinds");
      if (info && Array.isArray(info.kinds)) {
        downloadKinds = info.kinds;
        downloadKindsLoaded = true;
        showKinds();
      }
    } catch (e) {
      // 시작할 때 일시 실패해도 화면은 띄우고, 다시보기 탭에 들어올 때 다시 읽는다
    } finally {
      downloadKindsPromise = null;
    }
  })();
  return downloadKindsPromise;
}

async function loadReplay() {
  const [st] = await Promise.all([
    loadReplayState(),
    downloadKindsLoaded ? null : loadDownloadKinds(),
  ]);
  if (st && st.ready) { loadJobs(); for (const mode of DOWNLOAD_MODES) mode.load(); }
}

function tickReplay() {
  loadJobs();
  for (const mode of DOWNLOAD_MODES) if (mode.tick) mode.tick();
}

function bindDownloads() {
  $("analyze-form").addEventListener("submit", runAnalysis);
  $("enqueue").addEventListener("click", enqueueSelected);
  $("jobs-cancel-all").addEventListener("click", cancelAllJobs);
  $("jobs-remove-unfinished").addEventListener("click", removeUnfinishedJobs);
  $("replay-pause-all").addEventListener("click", togglePauseAll);
  for (const btn of document.querySelectorAll("[data-filter]")) {
    btn.addEventListener("click", () => {
      jobFilter = btn.dataset.filter;
      for (const b of document.querySelectorAll("[data-filter]")) b.setAttribute("aria-selected", String(b === btn));
      loadJobs();
    });
  }
  bindReplayPanes();
  replayMode(replayPaneWanted || "url"); // 채널 목록이 없으면 주소로 받기와 작업만 있다. 목록은 공급자를 받은 뒤 연다
  for (const mode of DOWNLOAD_MODES) mode.bind();
  loadDownloadKinds();
}

registerView("replay", {
  load: loadReplay, tick: tickReplay, bind: bindDownloads,
  hash: () => (replayPaneNow ? `#replay/${replayPaneNow}` : "#replay"),
  // #replay/list·url·jobs로 열면 그 칸을 연다(채널 목록은 공급자를 받은 뒤에 열린다)
  fromHash: (part) => { if (REPLAY_PANES.includes(part)) { replayPaneWanted = part; if (replayPanes().includes(part)) replayMode(part); } },
  hashChange: (part) => { if (REPLAY_PANES.includes(part)) { replayPaneWanted = part; replayMode(part); } },
});
// 탭 배지와 위쪽 안내는 어느 화면에서든 갱신한다(보기 전용 모드는 빼고)
registerBackground(() => {
  api("GET", "/api/replay/status").then((st) => { showReplayBadge(st.active); showAdmission(st); }).catch(() => null);
});

// ---- 다운로드 허용 시간대 규칙 ----
const WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"];
const WINDOW_MAX = 7;

function windowRuleRow(rule) {
  const r = rule || { days: [0, 1, 2, 3, 4, 5, 6], start: "09:00", end: "19:00" };
  const days = el("div", { class: "days" }, ...WEEKDAYS.map((name, index) => {
    const box = el("input", { type: "checkbox", value: String(index), "aria-label": `${name}요일` });
    box.checked = r.days.includes(index);
    return el("label", {}, box, el("span", { text: name }));
  }));
  const start = el("input", { type: "time", required: true, "aria-label": "시작", dataset: { field: "start" } });
  start.value = r.start;
  const end = el("input", { type: "time", required: true, "aria-label": "끝", dataset: { field: "end" } });
  end.value = r.end;
  // 규칙마다 그 시간대가 끝날 때 받는 중인 작업을 어떻게 할지 고른다. 새 줄은 전체 설정(규칙이 없을 때 보이는 고르기)을 물려받는다
  const action = el("select", { "aria-label": "시간대가 끝날 때 받는 중인 작업", title: "이 시간대가 끝날 때 받는 중인 작업", dataset: { field: "end_action" } },
    el("option", { value: "pause", text: "다음에 이어받기" }),
    el("option", { value: "finish", text: "끝까지 받기" }));
  action.value = r.end_action || defaultEndAction();
  // 대상: 전체이거나 다운로드 화면에 등록한 채널 하나. 채널을 고른 규칙은 그 채널의 작업에만 쓰고, 전체 규칙보다 먼저다
  const target = el("select", { "aria-label": "이 규칙의 대상", dataset: { field: "target" } });
  fillTargetOptions(target, r.target || "");
  target.addEventListener("change", () => showWindowNow());
  const row = el("div", { class: "window-rule" }, target, days, start, el("span", { text: "–" }), end, action);
  // 줄마다 빼기(이 규칙 삭제), 마지막 줄에만 더하기(새 규칙)가 보인다
  row.append(el("span", { class: "rule-buttons" },
    el("button", { class: "icon-btn minus", type: "button", title: "이 규칙 삭제", "aria-label": "이 규칙 삭제", onclick: () => { row.remove(); showWindowNow(); } }),
    el("button", { class: "icon-btn plus rule-add", type: "button", title: "규칙 더하기", "aria-label": "규칙 더하기", onclick: addWindowRule })));
  return row;
}

// 규칙의 대상으로 고를 수 있는 채널(다운로드 화면에 등록한 채널). 값은 "플랫폼:채널 ID"
let windowChannels = [];

function fillTargetOptions(select, value) {
  const many = new Set(windowChannels.map((c) => c.platform)).size > 1;
  const options = [el("option", { value: "", text: "전체" }),
    ...windowChannels.map((c) => el("option", { value: `${c.platform}:${c.channel_id}`,
      text: many ? `${c.name} · ${c.platform_name || c.platform}` : c.name }))];
  if (value && !windowChannels.some((c) => `${c.platform}:${c.channel_id}` === value)) {
    options.push(el("option", { value, text: "지운 채널" })); // 저장된 규칙의 채널이 목록에 없다. 값은 그대로 둔다
  }
  select.replaceChildren(...options);
  select.value = value;
}

async function loadWindowChannels() {
  // 채널 목록을 내는 확장이 꺼져 있으면(목록 보기가 없다) 묻지 않고 전체만 고른다
  const data = DOWNLOAD_MODES.length ? await api("GET", "/api/replay/channels").catch(() => null) : null;
  windowChannels = data && Array.isArray(data.channels) ? data.channels : [];
  for (const select of document.querySelectorAll('#window-rules [data-field="target"]')) fillTargetOptions(select, select.value);
}

function defaultEndAction() {
  const picked = document.querySelector('[name="replay_window_end_action"]:checked');
  return picked && picked.value === "finish" ? "finish" : "pause";
}

function addWindowRule() {
  if ($("window-rules").children.length >= WINDOW_MAX) { toast(`규칙은 ${WINDOW_MAX}개까지입니다`, true); return; }
  $("window-rules").append(windowRuleRow());
  showWindowNow();
}

function collectWindowRules() {
  return Array.from($("window-rules").children).map((row) => ({
    days: Array.from(row.querySelectorAll(".days input:checked")).map((box) => Number(box.value)),
    start: row.querySelector("[data-field=start]").value,
    end: row.querySelector("[data-field=end]").value,
    end_action: row.querySelector("[data-field=end_action]").value,
    ...(row.querySelector("[data-field=target]").value ? { target: row.querySelector("[data-field=target]").value } : {}),
  }));
}

// 시각은 Asia/Seoul로 보인다
function seoulClock(iso) {
  return formatWhen(iso);
}

async function refreshWindowNow() {
  const apply = settingsReadOrder.start("window-status");
  const st = await api("GET", "/api/replay/status").catch(() => null);
  if (st && apply()) showWindowNow(st.admission);
}

// 안내 글은 저장된 상태(gate)와 지금 화면의 체크·규칙 줄을 함께 본다. gate를 주지 않으면 마지막에 받은 것을 쓴다
let windowGate = null;
function showWindowNow(gate) {
  if (gate !== undefined) windowGate = gate;
  const g = windowGate;
  const targets = Array.from($("window-rules").querySelectorAll('[data-field="target"]')).map((s) => s.value);
  const rows = targets.filter((value) => !value).length; // 대상이 전체인 규칙. 시간대 사용 체크는 이 규칙에만 쓴다
  const own = targets.length - rows; // 채널을 지정한 규칙. 체크와 상관없이 그 채널에 쓴다
  $("window-end-default").hidden = targets.length > 0; // 규칙이 있으면 끝 동작은 규칙 줄마다 고른다
  const box = document.querySelector('[name="replay_window_enabled"]');
  const checked = Boolean(box && box.checked);
  let text;
  if (checked && !rows) {
    text = "대상이 전체인 규칙을 하나 이상 더하십시오.";
  } else if (g && g.window_enabled && checked) {
    if (g.error) text = `저장된 규칙을 읽지 못해 받지 않습니다: ${g.error}`;
    else if (g.reasons && g.reasons.includes("window")) text = `지금은 시간대 밖입니다.${g.next_open_at ? ` ${seoulClock(g.next_open_at)}에 시작합니다.` : ""}`;
    else text = `지금은 시간대 안입니다.${g.closes_at ? ` ${seoulClock(g.closes_at)}까지.` : ""}`;
  } else if (g && g.window_enabled) {
    text = "저장하면 시간대를 쓰지 않고 언제든 받습니다.";
  } else if (checked) {
    text = "저장하면 대상이 전체인 규칙의 시간에만 새 다운로드를 시작합니다.";
  } else {
    text = rows ? "대상이 전체인 규칙이 있지만 시간대 사용이 꺼져 있어 지금은 언제든 받습니다. 위의 체크를 켜고 저장하면 규칙을 씁니다."
      : "시간대를 쓰지 않습니다. 언제든 받습니다.";
  }
  if (own) text += " 채널을 지정한 규칙은 위의 체크와 상관없이 그 채널에서 받는 작업에 쓰고, 전체 규칙보다 먼저입니다(채널 목록에서 골라 받은 작업).";
  $("window-now").textContent = text;
}

// ---- 설정의 "다시보기" 하위 탭. 이 확장의 설정 키만 다룬다 ----
registerSettingsPart("replay", {
  form: "settings-replay-form",
  rows: {
    key: "replay_window_rules",
    get: collectWindowRules,
    set(rules) { $("window-rules").replaceChildren(...rules.map(windowRuleRow)); },
    refresh: showWindowNow,
  },
  values(f) {
    return {
      replay_dir: f.replay_dir.value.trim(),
      replay_min_free_bytes: Math.round(Number(f.replay_min_free_gib.value) * 1024 ** 3),
      replay_connections: Number(f.replay_connections.value),
      replay_segment_connections: Number(f.replay_segment_connections.value),
      replay_pause_while_recording: f.replay_pause_while_recording.checked,
      replay_preallocate: f.replay_preallocate.checked, //
      replay_window_enabled: f.replay_window_enabled.checked,
      replay_window_end_action: f.replay_window_end_action.value,
      replay_window_rules: collectWindowRules(),
      // 같은 탭에 다른 확장이 넣은 설정 칸(예: youtube_video_codec)
      ...Object.fromEntries(Array.from(f.querySelectorAll("[data-ext-setting]")).map((n) => [n.dataset.extSetting, n.value])),
    };
  },
  fill(f, s) {
    f.replay_dir.value = s.replay_dir;
    const legacyRow = $("replay-legacy-row");
    if (legacyRow) {
      const legacy = s.replay_legacy_dir || "";
      legacyRow.hidden = !legacy;
      $("replay-legacy-dir").textContent = legacy;
    }
    f.replay_min_free_gib.value = gib(s.replay_min_free_bytes);
    f.replay_connections.value = s.replay_connections;
    f.replay_segment_connections.value = s.replay_segment_connections;
    // 녹화 중 멈춤과 다운로드 허용 시간대
    f.replay_pause_while_recording.checked = s.replay_pause_while_recording;
    f.replay_preallocate.checked = s.replay_preallocate !== false;
    f.replay_window_enabled.checked = s.replay_window_enabled;
    f.replay_window_end_action.value = s.replay_window_end_action;
    this.rows.set(s.replay_window_rules);
    showWindowNow();
    for (const n of f.querySelectorAll("[data-ext-setting]")) if (s[n.dataset.extSetting] != null) n.value = s[n.dataset.extSetting];
    refreshWindowNow(); // 저장한 뒤에도 안내 글이 새 상태를 따른다
  },
  load() { refreshWindowNow(); loadWindowChannels(); },
  bind() {
    $("window-add").addEventListener("click", addWindowRule);
    const windowBox = document.querySelector('[name="replay_window_enabled"]');
    if (windowBox) windowBox.addEventListener("change", () => showWindowNow());
  },
});
