"use strict";
// 채널 화면. 카드, 채널 추가·수정 창, 주소 인식. 뼈대(app.js)의 공통 함수를 쓰고 registerView로 자기 화면을 등록한다.

const QUALITIES = ["best", "2160p", "1440p", "1080p", "720p", "480p", "360p", "144p", "worst"];
let channels = [];
let editing = null; // 고치는 채널 { channel_id, platform }
let editParts = []; // 수정 창의 확장 칸이 돌려준 것 [{ save }]

// ---- 채널 화면의 확장 접점 ----
// 확장은 registerChannelPart({ name, open(ch, slot), edit(ch, box) })로 칸을 채운다. 중심부는 칸의 내용을 모른다.
//   open(ch, slot): 카드를 펼쳤을 때. slot = { board, foot(요소), cells(list|null), media: { show(node, caption), reset(),
//     action(node|null) } }. 돌려주는 { update(ch), close() }는 갱신·닫을 때 부른다. 쓰지 않으면 null
//   edit(ch, box): 채널 수정 창의 확장 칸. 돌려주는 { save() }는 채널을 저장한 뒤 부른다. 쓰지 않으면 null
// 카드의 작은 표지는 채널 API의 ch.ext.<확장>.badge 글이다
const CHANNEL_PARTS = [];

function registerChannelPart(spec) {
  CHANNEL_PARTS.push(spec);
}

// 요청 간격 지키기(여러 창이 함께 쓰는 쿨다운). left()는 남은 초, take()는 쓸 수 있으면 잡고 true
function makeCooldown(seconds, clock = () => Date.now()) {
  let until = 0;
  return {
    left() { return Math.max(0, Math.ceil((until - clock()) / 1000)); },
    take() {
      if (until > clock()) return false;
      until = clock() + seconds * 1000;
      return true;
    },
    hold(sec) { until = Math.max(until, clock() + Math.max(0, sec) * 1000); },
  };
}

// 채널은 (플랫폼, 채널 ID)다. 기본 플랫폼 채널의 주소에는 플랫폼을 적지 않고 다른 플랫폼은 ?platform=을 붙인다
function channelPath(ch, tail = "") {
  const query = ch.platform && ch.platform !== defaultPlatform ? `?platform=${encodeURIComponent(ch.platform)}` : "";
  return `/api/channels/${ch.channel_id}${tail}${query}`;
}

function sameChannel(a, b) {
  return a.channel_id === b.channel_id && (a.platform || defaultPlatform) === (b.platform || defaultPlatform);
}


// ---- 채널 ----
// 채널 카드 색: 녹화 중 녹색, 녹화하지 않음 노란색, 오류 붉은색.
// 오류는 오류 표시(연속 실패·디스크 부족 등)가 켜졌거나 실패 뒤 다시 시도를 기다리는(대기) 상태다
function channelHealth(ch) {
  if (ch.error_flag || ch.state === "backoff") return "error";
  if (ch.state === "recording") return "recording";
  return "idle";
}

// 썸네일 위에 올리는 상태 표시. 색만으로 구분하지 않고 글자를 함께 쓴다
function stateText(ch) {
  if (ch.error_flag) return "오류";
  if (ch.state === "backoff") return "대기";
  if (ch.state === "recording") return `녹화 ${hms(ch.elapsed)}`;
  return ch.state_label;
}

const SVG_NS = "http://www.w3.org/2000/svg";
// 상태 아이콘(자체 그림). 방송 중이 아니거나 썸네일을 못 불러오면 이것만 보인다
const ICONS = {
  recording: ["M12 7a5 5 0 1 0 0 10a5 5 0 1 0 0-10z", "M12 2a10 10 0 1 0 0 20a10 10 0 1 0 0-20zm0 2a8 8 0 1 1 0 16a8 8 0 1 1 0-16z"],
  watching: ["M12 5C6.5 5 2.7 9.4 1.5 12c1.2 2.6 5 7 10.5 7s9.3-4.4 10.5-7C21.3 9.4 17.5 5 12 5zm0 2c3.9 0 6.9 3 8.2 5c-1.3 2-4.3 5-8.2 5s-6.9-3-8.2-5C5.1 10 8.1 7 12 7z", "M12 9a3 3 0 1 0 0 6a3 3 0 1 0 0-6z"],
  finalizing: ["M12 3a9 9 0 1 0 9 9h-2a7 7 0 1 1-7-7z", "M11 7h2v6h-2z", "M11 11h5v2h-5z"],
  error: ["M12 2L1 21h22zm0 4.2L19.6 19H4.4z", "M11 10h2v5h-2zm0 6h2v2h-2z"],
  stopped: ["M7 5h3v14H7zm7 0h3v14h-3z"],
  adult: ["M12 2a10 10 0 1 0 0 20a10 10 0 1 0 0-20zm0 2a8 8 0 0 1 6.3 12.9L7.1 5.7A8 8 0 0 1 12 4zM5.7 7.1l11.2 11.2A8 8 0 0 1 5.7 7.1z"],
};

function icon(kind) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("class", "icon");
  for (const d of ICONS[kind] || ICONS.stopped) {
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    svg.append(path);
  }
  return svg;
}

function iconKind(ch) {
  if (ch.adult) return "adult";
  const health = channelHealth(ch);
  if (health === "error") return "error";
  if (ch.state === "recording") return "recording";
  if (ch.state === "finalizing") return "finalizing";
  if (ch.state === "watching") return "watching";
  return "stopped";
}

// 썸네일 주소는 상태를 갱신할 때 함께 바꾸되 1분에 한 번 이하다. 같은 그림 요소를 다시 써서 깜빡이지 않게 한다
const THUMB_MIN_MS = 60000;
const thumbs = new Map();

function thumbnail(key, ch) {
  if (!ch.thumb_url || ch.adult) { thumbs.delete(key); return null; }
  const now = Date.now();
  let entry = thumbs.get(key);
  if (!entry) {
    const img = el("img", { class: "thumb-img", alt: "", loading: "lazy", decoding: "async", referrerpolicy: "no-referrer" });
    entry = { img, url: "", at: 0, failed: false };
    img.addEventListener("error", () => { entry.failed = true; img.hidden = true; });
    img.addEventListener("load", () => { entry.failed = false; img.hidden = false; });
    thumbs.set(key, entry);
  }
  if (entry.url !== ch.thumb_url && now - entry.at >= THUMB_MIN_MS) {
    entry.url = ch.thumb_url;
    entry.at = now;
    entry.failed = false;
    entry.img.src = ch.thumb_url;
  }
  return entry.failed ? null : entry.img;
}

function cardSubline(ch) {
  // 녹화 중: 받은 용량과 파일의 시작 시각. 감시 등: 마지막 녹화의 날짜와 길이. 오류: 사유와 연속 실패 횟수
  const health = channelHealth(ch);
  if (health === "error") {
    const reason = viewOnly ? (ch.error_reason || "녹화 실패") : (ch.error || "녹화 실패");
    return ch.error_count ? `연속 실패 ${ch.error_count}회 · ${reason}` : reason; // 횟수를 앞에 둬 줄임에 가리지 않게
  }
  if (ch.state === "recording") {
    const parts = [];
    if (ch.bytes) parts.push(bytes(ch.bytes));
    if (ch.file_started_at) parts.push(`${formatWhen(ch.file_started_at)}부터`);
    return parts.join(" · ") || "받기 시작";
  }
  const prefix = ch.state === "finalizing" ? "마무리 중 · " : "";
  if (ch.last_started_at) return `${prefix}마지막 녹화 ${formatWhen(ch.last_started_at, { time: false })} · ${hms(ch.last_seconds)}`;
  return `${prefix}녹화 기록 없음`;
}

// 받고 있는 지난 부분: "지난 부분 받는 중 3.2/5.0시간"
function pastText(past) {
  if (!past) return "";
  const what = { running: "받는 중", assembling: "정리 중" }[past.status] || "잠시 멈춤";
  const hours = (sec) => (Math.max(0, sec) / 3600).toFixed(1);
  return `지난 부분 ${what} ${hours(past.done_seconds)}/${hours(past.total_seconds)}시간`;
}

function pastLine(ch) {
  const text = pastText(ch.past);
  if (!text) return null;
  return el("div", { class: "card-past" }, el("span", { class: "ell", title: text, text }),
    ch.past.status === "assembling" ? null : el("button", { class: "btn small", type: "button", text: "그만 받기",
      title: "지난 부분을 그만 받고 받은 데까지 남깁니다. 실시간 녹화는 계속합니다", dataset: { action: "past-stop" },
      onclick: () => act(() => api("POST", channelPath(ch, "/past/stop")), (r) => r.result).then(loadChannels) }));
}

function channelCard(ch, index) {
  const recording = ch.state === "recording";
  const health = channelHealth(ch);
  const key = ch.channel_id || `#${index}`;
  const img = thumbnail(key, ch);
  const thumb = el("div", { class: "thumb" }, img || el("div", { class: "thumb-icon" }, icon(iconKind(ch))),
    el("span", { class: `overlay state ${health}`, text: stateText(ch) }),
    recording && ch.quality_label ? el("span", { class: "overlay quality", text: ch.quality_label }) : null,
    ch.adult ? el("span", { class: "overlay adult", text: "연령 제한" }) : null,
    ...extBadges(ch),
  );
  const body = el("div", { class: "card-body" },
    el("div", { class: "card-name" }, el("strong", { text: ch.name }),
      // 플랫폼이 둘 이상 들어 있으면 줄마다 짧은 표지
      platforms.length > 1 && ch.platform_name ? el("span", { class: "badge platform-badge", text: ch.platform_name }) : null),
    // 꺼진 플랫폼의 채널은 남아 있고 감시만 멈춘다
    ch.platform_off ? el("div", { class: "card-sub platform-off", text: ch.platform_note || "플랫폼이 꺼져 있습니다" }) : null,
    el("div", { class: "card-title", title: ch.live_title || "", text: ch.live_title || (recording ? "제목 없음" : "방송 중이 아님") }),
    el("div", { class: "card-sub", title: cardSubline(ch), text: cardSubline(ch) }),
  );
  if (ch.file) body.append(el("div", { class: "card-file", title: ch.file, text: ch.file }));
  const past = viewOnly ? null : pastLine(ch);
  if (past) body.append(past);
  const dataset = { state: ch.state, health };
  if (viewOnly) return el("article", { class: "card", dataset }, thumb, body);

  const auto = el("input", { type: "checkbox", "aria-label": "자동 녹화" });
  auto.checked = ch.auto_record;
  auto.addEventListener("change", async () => {
    const ok = await act(() => api("PATCH", channelPath(ch), { auto_record: auto.checked }),
      auto.checked ? "자동 녹화를 켰습니다" : "자동 녹화를 껐습니다");
    if (!ok) auto.checked = !auto.checked;
    loadChannels();
  });
  const primary = recording || ch.state === "backoff"
    ? el("button", { class: "btn danger", text: "중지", dataset: { action: "stop" },
      onclick: () => act(() => api("POST", channelPath(ch, "/stop")), (r) => r.result).then(loadChannels) })
    : el("button", { class: "btn primary", text: "지금 녹화", dataset: { action: "start" },
      onclick: () => act(() => api("POST", channelPath(ch, "/start")), (r) => r.result).then(loadChannels) });
  body.append(el("div", { class: "card-controls" },
    el("label", { class: "switch" }, auto, "자동"),
    el("span", { class: "grow" }),
    primary,
    el("button", { class: "btn small", text: "수정", dataset: { action: "edit" }, onclick: () => openChannelDialog(ch) }),
  ));
  dataset.channel = ch.channel_id;
  const card = el("article", { class: "card expandable", dataset, tabindex: "0", "aria-label": `${ch.name} 펼쳐 보기` }, thumb, body);
  // 카드를 누르면 펼친 창. 카드 안의 단추·스위치를 누를 때는 열지 않는다
  card.addEventListener("click", (e) => { if (!e.target.closest("button, input, label, a, select")) openExpand(ch, card); });
  card.addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target === card) openExpand(ch, card); });
  if (expanded && expanded.key === cardKey(ch)) card.classList.add("picked");
  return card;
}

function cardKey(ch) {
  return `${ch.platform || defaultPlatform}/${ch.channel_id}`;
}

// 확장이 채널 API로 준 작은 표지(썸네일 왼쪽 아래)
function extBadges(ch) {
  return Object.values(ch.ext || {}).filter((x) => x && typeof x.badge === "string" && x.badge)
    .slice(0, 1).map((x) => el("span", { class: "overlay ext-badge", text: x.badge }));
}

// 채널에 플랫폼이 둘 이상 섞여 있을 때만 플랫폼 거르기 단추를 보인다. 위쪽 탭은 늘리지 않는다
let channelFilter = "";

function showPlatformFilter() {
  const box = $("channel-filter");
  // 꺼진 플랫폼은 거르기 단추에서 감춘다
  const used = [...new Set(channels.map((ch) => ch.platform).filter((id) => id && usablePlatforms().some((p) => p.id === id)))];
  if (viewOnly || used.length < 2) {
    channelFilter = "";
    box.hidden = true;
    box.replaceChildren();
    return;
  }
  if (channelFilter && !used.includes(channelFilter)) channelFilter = "";
  const button = (value, text) => el("button", {
    class: "btn small", type: "button", text, "aria-pressed": String(channelFilter === value),
    onclick: () => { channelFilter = value; loadChannels(); },
  });
  box.replaceChildren(button("", "전체"), ...used.map((id) => button(id, (platformOf(id) || { name: id }).name)));
  box.hidden = false;
}

// 채널이 많아 한 바퀴가 늘어났거나 플랫폼 창구가 멈췄으면 알린다. 저장 폴더가 플랫폼 폴더 밖인 것도 함께 알린다
function showGateNote(gates, outside) {
  const box = $("gate-note");
  const lines = Object.entries(gates || {}).map(([pid, g]) => {
    const name = (platformOf(pid) || { name: pid }).name;
    if (g.paused) return `${name}: 플랫폼이 확인을 막아 확인을 멈췄습니다(약 ${Math.ceil(g.pause_left / 60)}분 남음)`;
    return `${name}: ${g.note}`;
  });
  if (outside?.channels) lines.push(`저장 폴더가 플랫폼 폴더 밖이라 녹화하지 않는 채널 ${outside.channels}개`);
  if (outside?.sessions) lines.push(`파일이 플랫폼 폴더 밖에 있어 닫지 못한 녹화 기록 ${outside.sessions}개`);
  box.textContent = lines.join(" / ");
  box.hidden = !lines.length;
}

function addCard() {
  // 마지막 칸은 채널 추가 카드다
  return el("button", { class: "card add-card", id: "add-channel", type: "button", onclick: () => openChannelDialog(null) },
    el("span", { class: "plus", text: "+" }), el("span", { text: "채널 추가" }));
}

function showDisk(disk) {
  // 상단 오른쪽에 녹화 디스크의 여유 공간을 늘 보인다
  const box = $("disk");
  if (!disk) { box.textContent = "여유 공간 ?"; return; }
  box.textContent = `여유 ${bytes(disk.free)}`;
  box.title = `녹화 디스크 여유 ${bytes(disk.free)} / 전체 ${bytes(disk.total)}`;
  box.classList.toggle("low", disk.total > 0 && disk.free / disk.total < 0.05);
}

async function fetchChannels() {
  const data = await api("GET", viewOnly ? "/api/view/channels" : "/api/channels");
  channels = data.channels;
  showDisk(data.disk);
  showGateNote(data.gates, data.outside);
  return data;
}

async function loadChannels() {
  try { await fetchChannels(); } catch (e) { $("refreshed").textContent = "갱신 실패: " + e.message; return; }
  if (currentView !== "channels") return;
  const list = $("channel-list");
  // 포커스가 카드 안의 입력칸에 있으면 다시 그리지 않는다(누르던 스위치가 사라지지 않게)
  if (list.contains(document.activeElement) && document.activeElement.tagName === "INPUT") return;
  showPlatformFilter();
  const shown = channels.filter((ch) => !channelFilter || ch.platform === channelFilter);
  const cards = shown.map((ch) => channelCard(ch, channels.indexOf(ch) + 1));
  if (!viewOnly) cards.push(addCard());
  if (!cards.length) cards.push(el("div", { class: "empty", text: "등록한 채널이 없습니다." }));
  list.replaceChildren(...cards);
  $("refreshed").textContent = "갱신 " + formatWhen(Date.now(), { date: false, seconds: true });
  if (expanded) {
    const now = channels.find((c) => cardKey(c) === expanded.key);
    if (now) updateExpand(now); else closeExpand(true);
  }
}

// ---- 카드 펼치기(D 대시보드 분할) ----
const EXPAND_BASE = [1000, 600]; // 기준 크기. 화면 안에 들어가게 같은 비율로 줄인다
const EXPAND_NARROW = 760; // 이보다 좁은 화면은 한 열(창 높이 = 화면 높이)
const clampNum = (v, a, b) => Math.min(Math.max(v, a), Math.max(a, b));
let expanded = null; // { key, ch, node, card, place, parts, lastFocus }

// 펼치는 자리(순수 함수). card는 카드의 화면 좌표 { left, top, width, height }, view는 창이 들어갈 범위
// { left, top, right, bottom }. 카드 중심이 범위 중심에서 떨어진 비율(ux, uy ∈ [-1, 1])로 고정점 비율 fx = (1+ux)/2,
// fy = (1+uy)/2를 정하고, 창의 그 비율 점을 카드의 같은 비율 점에 맞춘다(11시 카드 → 5시 쪽, 12시 → 6시, 1시 → 7시,
// 가운데 → 사방). 범위를 넘으면 안으로 민다
function expandPlace(card, view, opts = {}) {
  const base = opts.base || EXPAND_BASE;
  const vw = view.right - view.left;
  const vh = view.bottom - view.top;
  const narrow = Boolean(opts.narrow);
  let w;
  let h;
  if (narrow) {
    w = vw;
    h = vh;
  } else {
    const k = Math.min(1, vw / base[0], vh / base[1]);
    w = base[0] * k;
    h = base[1] * k;
  }
  const ux = clampNum((card.left + card.width / 2 - (view.left + view.right) / 2) / (vw / 2), -1, 1);
  const uy = clampNum((card.top + card.height / 2 - (view.top + view.bottom) / 2) / (vh / 2), -1, 1);
  const fx = (1 + ux) / 2;
  const fy = (1 + uy) / 2;
  const x = clampNum(card.left + card.width * fx - w * fx, view.left, view.right - w);
  const y = clampNum(card.top + card.height * fy - h * fy, view.top, view.bottom - h);
  return { x, y, w, h, fx, fy, narrow };
}

// 카드 자리만 보이게 자르는 clip-path(펼치기·닫기 애니메이션의 시작·끝)
function expandInset(place, card) {
  const dx = card.left - place.x;
  const dy = card.top - place.y;
  const px = (v) => `${Math.max(0, Math.round(v))}px`;
  return `inset(${px(dy)} ${px(place.w - dx - card.width)} ${px(place.h - dy - card.height)} ${px(dx)} round 18px)`;
}

function expandView() {
  const bar = document.querySelector(".topbar");
  const top = (bar ? Math.max(0, bar.getBoundingClientRect().bottom) : 0) + 12;
  return { left: 16, top, right: window.innerWidth - 16, bottom: window.innerHeight - 16 };
}

const reduceMotion = () => window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

// 녹화 쪽 값(데이터). 표시는 renderExpand가 한다
function recordFacts(ch) {
  const recording = ch.state === "recording";
  const cells = [
    { key: "quality", order: 15, label: "화질·코덱", value: recording ? (ch.quality_label || ch.quality || "-") : (ch.quality || "-") },
    { key: "bytes", order: 30, label: "받은 양", value: recording && ch.bytes ? bytes(ch.bytes) : "-", brief: true },
    { key: "started", order: 45, label: "시작", value: recording && ch.file_started_at ? formatWhen(ch.file_started_at) : "-" },
    { key: "last", order: 50, label: "마지막 녹화",
      value: ch.last_started_at ? `${formatWhen(ch.last_started_at, { time: false })} · ${hms(ch.last_seconds)}` : "기록 없음" },
    { key: "auto", order: 60, label: "자동 녹화", value: ch.auto_record ? "켬" : "끔" },
  ];
  return {
    name: ch.name, platform: platforms.length > 1 ? ch.platform_name : (ch.platform_name || ""), title: ch.live_title || (recording ? "제목 없음" : "방송 중이 아님"),
    health: channelHealth(ch), recording, state: stateText(ch), quality: recording ? ch.quality_label : "",
    thumb: ch.adult ? null : ch.thumb_url, icon: iconKind(ch), cells,
  };
}

function expandCells(facts, extCells) {
  // 확장 칸이 있으면 확장 값과 녹화의 짧은 값(받은 양)을, 없으면 녹화 값 전부를 보인다(같은 격자)
  const cells = extCells && extCells.length ? [...extCells, ...facts.cells.filter((c) => c.brief)] : facts.cells;
  return cells.slice().sort((a, b) => (a.order || 0) - (b.order || 0)).slice(0, 6);
}

function buildExpand() {
  const node = el("section", { class: "expand", role: "dialog", "aria-modal": "true", tabindex: "-1" });
  const refs = {
    close: el("button", { class: "expand-x", type: "button", "aria-label": "닫기", text: "✕", onclick: () => closeExpand() }),
    picture: el("div", { class: "expand-picture" }),
    tl: el("div", { class: "expand-tl" }),
    caption: el("span", { class: "expand-tag" }),
    action: el("span", { class: "expand-action" }),
    name: el("strong", { class: "expand-name ell" }), badge: el("span", { class: "badge" }), title: el("div", { class: "expand-title ell" }),
    board: el("div", { class: "expand-board", hidden: true }),
    kv: el("div", { class: "expand-kv" }),
    buttons: el("div", { class: "expand-buttons" }),
    foot: el("div", { class: "expand-foot", hidden: true }),
  };
  const media = el("div", { class: "expand-media" }, refs.picture, refs.tl,
    el("div", { class: "expand-bl" }, refs.caption, el("span", { class: "grow" }), refs.action));
  const head = el("div", { class: "expand-head" }, el("div", { class: "expand-name-row" }, refs.name, refs.badge), refs.title);
  node.append(refs.close, media, el("div", { class: "expand-side" }, head, refs.board, refs.kv, refs.buttons), refs.foot);
  node.addEventListener("keydown", trapFocus);
  return { node, refs };
}

function renderExpand(state) {
  const { refs, facts, ext } = state;
  refs.name.textContent = facts.name;
  refs.badge.textContent = facts.platform || "";
  refs.badge.hidden = !facts.platform;
  refs.title.textContent = facts.title;
  refs.title.title = facts.title;
  state.node.dataset.health = facts.health;
  const tag = el("span", { class: `expand-tag state ${facts.health}` }, facts.recording ? el("span", { class: "rec-dot" }) : null, facts.state);
  // replaceChildren은 null을 글자 "null"로 넣으므로 빠진 칸은 걸러 넘긴다
  refs.tl.replaceChildren(...[tag, facts.quality ? el("span", { class: "expand-tag", text: facts.quality }) : null].filter(Boolean));
  if (!ext.media) {
    // 확장이 그림을 주지 않으면 방송 썸네일(1분 규칙은 카드와 같은 캐시를 쓴다) 또는 상태 그림
    const img = facts.thumb ? thumbnail(`${state.key}#x`, { thumb_url: facts.thumb }) : null;
    refs.picture.replaceChildren(img ? img : el("div", { class: "thumb-icon" }, icon(facts.icon)));
    refs.caption.textContent = img ? "방송 썸네일(1분 간격)" : "썸네일 없음";
  }
  refs.kv.replaceChildren(...expandCells(facts, ext.cells).map((c) => el("div", { class: `expand-cell ${c.tone || ""}`, dataset: { key: c.key } },
    el("div", { class: "lbl", text: c.label }), el("div", { class: "mid ell", text: c.value, title: c.value }))));
  refs.board.hidden = !refs.board.childElementCount;
  refs.foot.hidden = !refs.foot.childElementCount;
  state.node.classList.toggle("no-foot", refs.foot.hidden);
  fitExpand(state.node);
}

// 창 안에 스크롤이 생기지 않게: 넘치면 값 칸을 2개로(tight), 다음은 틈을 줄이고(squeeze), 그래도 넘치면
// 오른쪽·아래 칸을 같은 비율로 줄인다(--fit)
function expandRoom(node) {
  let room = node.clientHeight / Math.max(1, node.scrollHeight);
  for (const n of node.querySelectorAll(".expand-side, .expand-kv, .expand-foot")) {
    if (n.clientHeight) room = Math.min(room, n.clientHeight / Math.max(1, n.scrollHeight));
  }
  return room;
}

function fitExpand(node) {
  node.classList.remove("tight", "squeeze");
  node.style.removeProperty("--fit");
  for (const step of ["tight", "squeeze"]) {
    if (expandRoom(node) >= 0.999) return;
    node.classList.add(step);
  }
  const room = expandRoom(node);
  if (room < 0.999) node.style.setProperty("--fit", Math.max(0.6, room - 0.01).toFixed(3));
}

function expandButtons(state) {
  const ch = state.ch;
  const recording = ch.state === "recording" || ch.state === "backoff";
  const primary = recording
    ? el("button", { class: "btn danger", type: "button", text: "중지",
      onclick: () => act(() => api("POST", channelPath(ch, "/stop")), (r) => r.result).then(loadChannels) })
    : el("button", { class: "btn primary", type: "button", text: "지금 녹화",
      onclick: () => act(() => api("POST", channelPath(ch, "/start")), (r) => r.result).then(loadChannels) });
  state.refs.buttons.replaceChildren(primary,
    el("button", { class: "btn", type: "button", text: "수정", onclick: () => { closeExpand(true); openChannelDialog(ch); } }));
}

function openExpand(ch, card) {
  if (viewOnly) return;
  closeExpand(true);
  const rect = card.getBoundingClientRect();
  const place = expandPlace(rect, expandView(), { narrow: window.innerWidth < EXPAND_NARROW });
  const { node, refs } = buildExpand();
  node.classList.toggle("narrow", place.narrow);
  Object.assign(node.style, { left: `${place.x}px`, top: `${place.y}px`, width: `${place.w}px`, height: `${place.h}px` });
  node.setAttribute("aria-label", ch.name);
  const backdrop = el("div", { class: "expand-backdrop", onclick: () => closeExpand() });
  const state = { key: cardKey(ch), ch, node, refs, card, place, backdrop, parts: [], ext: { cells: null, media: false },
    facts: recordFacts(ch), lastFocus: document.activeElement };
  expanded = state;
  // 확장 칸: 오른쪽 위 판·아래 칸·값 칸·그림
  const slot = {
    board: refs.board, foot: refs.foot,
    cells(list) { state.ext.cells = Array.isArray(list) ? list : null; if (expanded === state) renderExpand(state); },
    media: {
      show(pic, caption) { state.ext.media = true; refs.picture.replaceChildren(pic); refs.caption.textContent = caption || ""; },
      reset() { state.ext.media = false; if (expanded === state) renderExpand(state); },
      caption(text) { refs.caption.textContent = text || ""; },
      action(btn) { refs.action.replaceChildren(...(btn ? [btn] : [])); },
    },
    refit() { if (expanded === state) renderExpand(state); },
  };
  for (const part of CHANNEL_PARTS) {
    if (!part.open) continue;
    try {
      const h = part.open(ch, slot);
      if (h) state.parts.push(h);
    } catch (e) { /* 확장 칸의 오류로 창을 막지 않는다 */ }
  }
  expandButtons(state);
  document.body.append(backdrop, node);
  document.documentElement.classList.add("expand-lock");
  card.classList.add("picked");
  renderExpand(state);
  requestAnimationFrame(() => backdrop.classList.add("on"));
  if (!reduceMotion() && node.animate) {
    node.animate([{ clipPath: expandInset(place, rect), opacity: 0.85 }, { clipPath: "inset(0 0 0 0 round 24px)", opacity: 1 }],
      { duration: 340, easing: "cubic-bezier(.2,.8,.2,1)" });
  }
  refs.close.focus({ preventScroll: true });
}

function updateExpand(ch) {
  const state = expanded;
  state.ch = ch;
  state.facts = recordFacts(ch);
  const card = document.querySelector(`#channel-list .card[data-channel="${ch.channel_id}"]`);
  if (card) state.card = card;
  expandButtons(state);
  for (const h of state.parts) { try { if (h.update) h.update(ch); } catch (e) { /* 무시 */ } }
  renderExpand(state);
}

function closeExpand(instant) {
  const state = expanded;
  if (!state) return;
  expanded = null;
  for (const h of state.parts) { try { if (h.close) h.close(); } catch (e) { /* 무시 */ } }
  document.documentElement.classList.remove("expand-lock");
  state.backdrop.remove();
  const done = () => {
    state.node.remove();
    if (state.card) state.card.classList.remove("picked");
    if (!instant && state.lastFocus && state.lastFocus.focus) state.lastFocus.focus({ preventScroll: true });
  };
  if (instant || reduceMotion() || !state.node.animate || !state.card || !state.card.isConnected) { done(); return; }
  const anim = state.node.animate([{ clipPath: "inset(0 0 0 0 round 24px)", opacity: 1 },
    { clipPath: expandInset(state.place, state.card.getBoundingClientRect()), opacity: 0.6 }],
  { duration: 240, easing: "cubic-bezier(.4,0,.2,1)" });
  anim.onfinish = done;
}

// 포커스를 창 안에 가둔다. Esc는 닫는다
function trapFocus(e) {
  if (e.key === "Escape") { e.preventDefault(); closeExpand(); return; }
  if (e.key !== "Tab" || !expanded) return;
  const items = [...expanded.node.querySelectorAll("button, [href], input, select, [tabindex]:not([tabindex='-1'])")]
    .filter((n) => !n.disabled && !n.closest("[hidden]"));
  if (!items.length) return;
  const first = items[0];
  const last = items[items.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
}

// 채널 주소나 ID에서 채널 ID를 뽑는다. 서버는 지금처럼 ID만 받는다(채널 ID 자리에 URL을 받지 않는다).
// 규칙은 플랫폼이 준다(channel_rule: id_pattern, hosts, path_prefix, error). 받는 모양: ID 그대로,
// https://<호스트>/<path_prefix>/<ID>, https://<호스트>/<ID>(채널 화면). 앞의 https://는 없어도 되고
// 뒤의 경로·쿼리·#는 무시한다. 그 밖의 호스트와 모양은 거부한다.
function channelRule(platformId) {
  const p = platformOf(platformId);
  return p ? p.channel_rule : null;
}

function parseChannelId(text, rule = channelRule()) {
  if (!rule) return null;
  // 대소문자를 가리는 ID(예: 유튜브 UC…)는 그대로 둔다
  const keep = Boolean(rule.case_sensitive);
  const idRe = new RegExp(rule.id_pattern, keep ? "" : "i");
  const norm = (v) => (keep ? v : v.toLowerCase());
  const value = String(text || "").trim();
  if (idRe.test(value)) return norm(value);
  let url;
  try {
    url = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(value) ? value : `https://${value}`);
  } catch (e) {
    return null;
  }
  if (!["https:", "http:"].includes(url.protocol)) return null;
  if (!rule.hosts.includes(url.hostname.toLowerCase())) return null;
  const parts = url.pathname.split("/").filter(Boolean);
  const id = parts[0] === rule.path_prefix ? parts[1] : parts[0];
  return id && idRe.test(id) ? norm(id) : null;
}

function defaultAddPlatform() {
  const usable = usablePlatforms();
  const def = usable.find((p) => p.id === defaultPlatform);
  return (def || usable[0] || {}).id || "";
}

function formPlatform() {
  const form = $("channel-form");
  return editing ? editing.platform : (form.platform.value || defaultAddPlatform());
}

// 조회가 필요한 이름(`@이름`). 플랫폼 규칙의 lookup_pattern으로 보고, 그 플랫폼 주소의 첫 경로(`/@이름`)도 받는다
function channelLookup(text, rule) {
  if (!rule || !rule.lookup_pattern) return null;
  const re = new RegExp(rule.lookup_pattern, "u");
  const value = String(text || "").trim();
  if (re.test(value)) return value;
  let url;
  try {
    url = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(value) ? value : `https://${value}`);
  } catch (e) {
    return null;
  }
  if (!["https:", "http:"].includes(url.protocol) || !rule.hosts.includes(url.hostname.toLowerCase())) return null;
  let first = url.pathname.split("/").filter(Boolean)[0] || "";
  try { first = decodeURIComponent(first); } catch (e) { return null; }
  return re.test(first) ? first : null;
}

// 채널 칸의 글: { id } 또는 { lookup }(저장할 때 서버가 조회), 못 읽으면 null
function readChannelText(text, platformId) {
  const rule = channelRule(platformId);
  const id = parseChannelId(text, rule);
  if (id) return { id };
  const lookup = channelLookup(text, rule);
  return lookup ? { lookup } : null;
}

// 붙여 넣은 주소로 플랫폼을 알아서 고른다. 한 플랫폼만 읽으면 그 플랫폼, 여럿이면 ""(고르게 한다), 없으면 null
function detectPlatform(text) {
  const value = String(text || "").trim();
  if (!value) return null;
  const hits = platforms.filter((p) => readChannelText(value, p.id));
  if (hits.length === 1) return hits[0].id;
  return hits.length ? "" : null;
}

function showChannelIdNote() {
  const form = $("channel-form");
  const note = $("channel-id-note");
  const raw = form.channel_id.value.trim();
  if (!raw || form.channel_id.disabled) { note.hidden = true; return null; }
  const found = editing ? null : detectPlatform(raw);
  const off = found && platforms.find((p) => p.id === found && p.enabled === false);
  if (off) {
    // 꺼진 플랫폼의 주소: 추가하지 않고 먼저 켜라고 안내한다
    note.textContent = (off.notice && off.notice.need_enable) || "이 플랫폼을 먼저 켜 주십시오";
    note.className = "form-error field-note";
    note.hidden = false;
    return null;
  }
  if (found && found !== form.platform.value) {
    form.platform.value = found;
    setChannelHint();
  }
  const rule = channelRule(formPlatform());
  const parsed = readChannelText(raw, formPlatform());
  if (parsed && parsed.id) note.textContent = `인식한 채널 ID: ${parsed.id}`;
  else if (parsed) note.textContent = `${parsed.lookup}: 저장할 때 채널을 조회해 ID와 이름을 채웁니다`;
  else if (found === "") note.textContent = "여러 플랫폼이 읽을 수 있는 글입니다. 플랫폼을 고르십시오";
  else note.textContent = rule ? rule.error : "플랫폼 정보를 받지 못했습니다";
  note.className = parsed ? "muted field-note" : "form-error field-note";
  note.hidden = false;
  return parsed;
}

function fillPlatformField() {
  const form = $("channel-form");
  const usable = usablePlatforms();
  form.platform.replaceChildren(...usable.map((p) => el("option", { value: p.id, text: p.name })));
  form.platform.value = defaultAddPlatform();
  $("channel-platform-field").hidden = usable.length < 2; // 플랫폼이 하나면 지금과 같게 보인다
  setChannelHint();
}

function setChannelHint() {
  const p = platformOf(formPlatform());
  const form = $("channel-form");
  form.channel_id.placeholder = p ? p.channel_hint : "";
  showFolderHint();
}

// 비워 두면 `<플랫폼 식별자>/<채널 이름>`에 저장한다. 이름 칸이 비어 있으면(조회로 채워질 이름) 그 자리를 글로 보인다.
// 이름의 못 쓰는 글자는 서버가 `_`로 바꾸고, 같은 폴더를 쓰는 채널이 있으면 끝에 채널 ID 앞 8자를 붙인다(안내 글은 어림이다)
function showFolderHint() {
  const form = $("channel-form");
  if (editing) { form.output_dir.placeholder = "비워 두면 바꾸지 않습니다"; return; }
  const p = platformOf(formPlatform());
  const name = form.name.value.trim().replace(/[\\/*?:"<>|+]/g, "_").replace(/\s+/g, " ").replace(/^[ ._]+|[ ._]+$/g, "");
  form.output_dir.placeholder = p ? `비워 두면 ${p.id}/${name || "(채널 이름)"}에 저장합니다` : "";
}

function openChannelDialog(ch) {
  const form = $("channel-form");
  const usable = usablePlatforms();
  editing = ch ? { channel_id: ch.channel_id, platform: ch.platform } : null;
  $("channel-dialog-title").textContent = ch ? "채널 수정" : "채널 추가";
  $("channel-error").hidden = true;
  form.reset();
  if (ch) {
    const list = usable.some((p) => p.id === ch.platform) ? usable : [...usable, platformOf(ch.platform)].filter(Boolean);
    form.platform.replaceChildren(...list.map((p) => el("option", { value: p.id, text: p.name })));
    form.platform.value = ch.platform;
    $("channel-platform-field").hidden = list.length < 2;
  } else {
    fillPlatformField();
  }
  form.platform.disabled = Boolean(ch); // 플랫폼도 채널 ID처럼 바꿀 수 없다
  const submitBtn = form.querySelector("button[type=submit]");
  if (!ch && usable.length === 0) {
    $("channel-error").textContent = "켜진 플랫폼이 없습니다. 설정 › 일반 › 플랫폼에서 사용할 플랫폼을 먼저 켜 주십시오";
    $("channel-error").hidden = false;
    if (submitBtn) submitBtn.disabled = true;
  } else if (submitBtn) {
    submitBtn.disabled = false;
  }
  setChannelHint();
  form.channel_id.value = ch ? ch.channel_id : "";
  form.channel_id.disabled = Boolean(ch); // 채널 ID는 수정할 수 없다
  $("channel-id-note").hidden = true;
  form.name.value = ch ? ch.name : "";
  form.output_dir.value = ch ? ch.output_dir : "";
  showFolderHint();
  form.quality.value = ch ? ch.quality : "best";
  form.extension.value = ch ? ch.extension : ".mp4";
  form.video_codec.value = ch && ch.video_codec ? ch.video_codec : "h264";
  form.auto_record.checked = ch ? ch.auto_record : true;
  $("channel-delete").hidden = !ch; // 삭제는 수정 창 안에 둔다(카드에는 주 버튼과 수정만)
  // 녹화 중에 바꾼 설정은 지금 파일에 적용되지 않는다(수신기는 시작할 때 받은 설정으로 끝까지 받는다)
  $("channel-recording-note").hidden = !(ch && ch.state === "recording");
  // 수정 창의 확장 칸(있는 채널을 고칠 때만)
  const box = $("channel-ext-edit");
  box.replaceChildren();
  editParts = [];
  if (ch) {
    for (const part of CHANNEL_PARTS) {
      if (!part.edit) continue;
      try {
        const h = part.edit(ch, box);
        if (h) editParts.push(h);
      } catch (e) { /* 확장 칸의 오류로 수정 창을 막지 않는다 */ }
    }
  }
  box.hidden = !box.childElementCount;
  $("channel-dialog").showModal();
}

async function submitChannel(event) {
  event.preventDefault();
  const form = $("channel-form");
  const fields = {
    name: form.name.value, output_dir: form.output_dir.value, quality: form.quality.value,
    extension: form.extension.value, auto_record: form.auto_record.checked, video_codec: form.video_codec.value,
  };
  try {
    if (editing) {
      // 바뀐 값만 보낸다
      const before = channels.find((c) => sameChannel(c, editing)) || {};
      const changes = {};
      for (const [key, value] of Object.entries(fields)) if (before[key] !== value) changes[key] = value;
      if (Object.keys(changes).length) await api("PATCH", channelPath(editing), changes);
      for (const h of editParts) if (h.save) await h.save(); // 채널을 저장한 뒤 확장 칸
    } else {
      const platform = formPlatform();
      const parsed = readChannelText(form.channel_id.value, platform);
      const offFound = detectPlatform(form.channel_id.value);
      const off = offFound && platforms.find((p) => p.id === offFound && p.enabled === false);
      if (off) throw new Error((off.notice && off.notice.need_enable) || "이 플랫폼을 먼저 켜 주십시오");
      if (!parsed) {
        showChannelIdNote();
        const legacyDefault = platform === defaultPlatform && channelRule(platform)?.id_pattern === "^[0-9a-f]{32}$";
        throw new Error(legacyDefault ? "채널 주소나 32자리 채널 ID를 넣으십시오" : "채널 주소나 채널 ID를 넣으십시오");
      }
      let channelId = parsed.id;
      if (parsed.lookup) {
        // `@이름`은 한 번 조회해 채널 ID와 이름으로 바꾼다. 찾지 못하면 까닭을 보이고 추가하지 않는다
        const found = await api("POST", "/api/channels/resolve", { text: parsed.lookup, platform });
        channelId = found.channel_id;
        if (!fields.name.trim() && found.name) { form.name.value = fields.name = found.name; showFolderHint(); }
      }
      if (!fields.name.trim()) throw new Error("표시 이름을 넣으십시오");
      // 조회로만 추가하는 플랫폼은 `@이름`을 그대로 보낸다(서버가 조회하며 핸들을 함께 기록한다)
      const rule = channelRule(platform) || {};
      const displayId = parsed.lookup && rule.lookup_only ? parsed.lookup : channelId;
      form.channel_id.value = displayId; // 주소를 넣었으면 뽑은 ID(조회 전용은 @핸들)로 바꿔 보여 준다
      const body = { channel_id: displayId, ...fields };
      if (platform !== defaultPlatform) body.platform = platform; // 기본 플랫폼이면 플랫폼을 적지 않는다
      await api("POST", "/api/channels", body);
    }
  } catch (e) {
    $("channel-error").textContent = e.message;
    $("channel-error").hidden = false;
    return;
  }
  $("channel-dialog").close();
  const wasRecording = editing && !$("channel-recording-note").hidden;
  toast(editing ? (wasRecording ? "채널을 수정했습니다. 녹화 중인 파일에는 적용되지 않고 다음 파일부터 적용됩니다" : "채널을 수정했습니다")
    : "채널을 추가했습니다");
  loadChannels();
}

async function removeChannel(ch) {
  const note = ch.state === "recording" ? "\n진행 중인 녹화는 중지하고 마무리합니다." : "";
  const actions = $("channel-delete").closest(".form-actions") || $("channel-form");
  const ok = await inlineConfirm(actions, `'${ch.name}' 채널을 지울까요? 녹화한 파일은 남습니다.${note}`, "삭제", {
    danger: true, trigger: $("channel-delete"),
  });
  if (!ok) return;
  const okDel = await act(() => api("DELETE", channelPath(ch)), "채널을 지웠습니다");
  if (okDel) $("channel-dialog").close();
  loadChannels();
}

function bindChannels() {
  for (const q of QUALITIES) $("channel-form").quality.append(el("option", { text: q }));
  fillPlatformField();
  $("channel-cancel").addEventListener("click", () => $("channel-dialog").close());
  $("channel-dialog").addEventListener("close", cancelInlineConfirm);
  $("channel-delete").addEventListener("click", () => {
    const ch = editing && channels.find((c) => sameChannel(c, editing));
    if (ch) removeChannel(ch);
  });
  $("channel-form").addEventListener("submit", submitChannel);
  $("channel-form").channel_id.addEventListener("input", showChannelIdNote);
  $("channel-form").name.addEventListener("input", showFolderHint);
  $("channel-form").platform.addEventListener("change", () => { setChannelHint(); showChannelIdNote(); });
}

registerView("channels", {
  load: loadChannels, tick: loadChannels, bind: bindChannels, ownsDisk: true,
  leave() { closeExpand(true); return true; },
});
window.addEventListener("resize", () => closeExpand(true)); // 창 크기가 바뀌면 닫는다
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && expanded) closeExpand(); });
// 다른 화면에서도 여유 공간을 갱신한다
registerBackground((spec) => { if (!spec || !spec.ownsDisk) fetchChannels().catch(() => null); }, { viewOnly: true });
