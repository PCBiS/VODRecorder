"use strict";
// 화면 뼈대: 시작, 화면 전환, 공통 요청·날짜·알림 띠 함수. 화면별 로직은 views/*.js에 있다.
// 서버에서 온 문자열은 전부 textContent로만 넣는다.

const REFRESH_MS = 5000; // 상태를 주기적으로 갱신한다
let csrf = "";
let currentView = "channels";
// 플랫폼 정보(이름·선택 기능·채널 주소 규칙·자격 이름)는 서버(/api/platforms)가 준다. 화면에 플랫폼 주소를 적지 않는다
let platforms = [];
let defaultPlatform = null;
let timer = null;
let viewOnly = false; // 관리자 계정이 없으면 보기 전용이다

const $ = (id) => document.getElementById(id);

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (value === true) node.setAttribute(key, "");
    else if (value !== false && value != null) node.setAttribute(key, value);
  }
  for (const child of children) if (child != null) node.append(child);
  return node;
}

function toast(message, isError) {
  const box = $("toast");
  box.textContent = message;
  box.className = isError ? "toast error" : "toast";
  box.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { box.hidden = true; }, isError ? 6000 : 3000);
}

// 다른 화면으로 옮겨 가는 중에 시작 코드가 멈추면 실패 안내를 띄우지 않는다
function leavingPage() {
  if (window.lrBoot) window.lrBoot.leaving();
}

// 로그인 화면으로는 한 번만 넘어간다. 한 번의 주기 조회에서 401이 여럿 와도 이동은 하나다.
// 비밀번호를 바꾸는 동안에는 붙잡아 둔다: 바꾸는 순간 세션이 끊겨 다른 조회가 401을 받는데,
// 그때 넘어가면 안내 문구를 보여 주지 못하고 채워진 폼 때문에 미저장 확인창까지 뜬다
let redirecting = false;
let platformOff = false;
let loginHeld = false;
let loginWanted = false;

function goLogin() {
  if (loginHeld) { loginWanted = true; return; }
  redirectOnce(lrHub("/login"));
}

function redirectOnce(path) {
  if (redirecting) return;
  redirecting = true;
  setTimeout(() => { redirecting = false; }, 3000); // 미저장 확인창에서 머물기를 고르면 다음 401에 다시 묻는다
  leavingPage();
  location.replace(path);
}

// 꺼진 플랫폼의 미저장 확인창에서 머물러도 주기 조회나 뒤늦은 답으로 다시 옮기지 않는다.
function onPlatformOff() {
  if (platformOff || !hubPrefix()) return;
  platformOff = true;
  stopRefresh();
  redirectOnce(lrHub("/"));
}

function holdLogin() {
  loginHeld = true;
  loginWanted = false;
}

// go가 참이면 무조건 넘어가고, 아니면 붙잡아 둔 동안 401이 왔을 때만 넘어간다
function releaseLogin(go) {
  loginHeld = false;
  if (go || loginWanted) { loginWanted = false; goLogin(); }
}

function stopRefresh() {
  clearInterval(timer);
  timer = null;
}

async function rawApi(method, url, body, opts) {
  const headers = {};
  if (method !== "GET") headers["X-CSRF-Token"] = csrf;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const resp = await fetch(url, {
    method, headers, credentials: "same-origin", body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (resp.status === 401 && !(opts && opts.own401)) { goLogin(); throw new Error("로그인이 필요합니다"); }
  if (resp.status === 403 && !viewOnly) {
    const data = await resp.clone().json().catch(() => ({}));
    if (data.view_only) { leavingPage(); location.reload(); throw new Error(data.error); } // 계정이 지워져 보기 전용이 됐다
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    if (resp.status === 409 && data?.code === "platform_off") onPlatformOff();
    const err = new Error(data.error || data.detail || `요청 실패 (${resp.status})`);
    err.status = resp.status;
    err.data = data; // 중복 거부의 영상 제목
    throw err;
  }
  return data;
}

// own401: 이 요청의 401은 세션 만료가 아니라 요청의 답이다(현재 비밀번호가 틀림). 넘어가지 않고 오류로 돌려준다
function api(method, path, body, opts) {
  return rawApi(method, lrUrl(path), body, opts);
}

async function act(fn, okMessage) {
  try {
    const result = await fn();
    if (okMessage) toast(typeof okMessage === "function" ? okMessage(result) : okMessage);
    return result;
  } catch (e) {
    toast(e.message, true);
    return null;
  }
}

// ---- 페이지 안 확인 줄 (confirm/alert 대체) ----
let activeInlineConfirm = null;

function _confirmContent(text) {
  const blocks = String(text || "").split(/\n\n+/);
  const nodes = [];
  if (blocks.length >= 3 && blocks[1].includes("\n")) {
    nodes.push(el("p", { class: "inline-confirm-text", text: blocks[0] }));
    nodes.push(el("ul", { class: "inline-confirm-list" },
      ...blocks[1].split("\n").filter(Boolean).map((line) => el("li", { text: line }))));
    for (const tail of blocks.slice(2)) nodes.push(el("p", { class: "inline-confirm-text", text: tail }));
  } else {
    const lines = String(text || "").split("\n").filter((l, i) => i === 0 || l.length > 0);
    if (lines.length) nodes.push(el("p", { class: "inline-confirm-text", text: lines[0] }));
    for (const sub of lines.slice(1)) nodes.push(el("p", { class: "inline-confirm-sub", text: sub }));
  }
  return nodes;
}

function closeInlineConfirm(result) {
  const cur = activeInlineConfirm;
  if (!cur) return;
  activeInlineConfirm = null;
  document.removeEventListener("keydown", cur.onKey, true);
  cur.mountNode.remove();
  cur.resolve(Boolean(result));
}

function cancelInlineConfirm() {
  if (activeInlineConfirm) closeInlineConfirm(false);
}

function hasInlineConfirmFor(trigger) {
  if (!activeInlineConfirm) return false;
  if (!activeInlineConfirm.bar.isConnected) { closeInlineConfirm(false); return false; }
  return Boolean(trigger && activeInlineConfirm.trigger === trigger);
}

function cancelInlineConfirmFor(trigger) {
  if (hasInlineConfirmFor(trigger)) closeInlineConfirm(false);
}

function isInlineConfirmInside(container) {
  if (!activeInlineConfirm) return false;
  if (!activeInlineConfirm.bar.isConnected) { closeInlineConfirm(false); return false; }
  return Boolean(container && container.contains(activeInlineConfirm.mountNode));
}

function inlineConfirm(host, text, okLabel = "확인", opts = {}) {
  const { cancelLabel = "취소", danger = false, place = "after", trigger = host } = opts || {};
  if (!host || !(host instanceof Element)) return Promise.resolve(false);
  if (activeInlineConfirm) {
    if (!activeInlineConfirm.bar.isConnected) {
      closeInlineConfirm(false);
    } else if (activeInlineConfirm.trigger === trigger) {
      activeInlineConfirm.okBtn.focus({ preventScroll: true });
      return Promise.resolve(false);
    } else {
      closeInlineConfirm(false);
    }
  }
  return new Promise((resolve) => {
    const msgBox = el("div", { class: "inline-confirm-msg", role: "alert", "aria-live": "assertive" },
      ..._confirmContent(text));
    const okBtn = el("button", { class: danger ? "btn small danger" : "btn small primary", type: "button", text: okLabel });
    const cancelBtn = el("button", { class: "btn small", type: "button", text: cancelLabel });
    const bar = el("div", { class: `inline-confirm${danger ? " is-danger" : ""}` },
      msgBox, el("div", { class: "inline-confirm-actions" }, okBtn, cancelBtn));
    let mountNode = bar;
    if (host.tagName === "TR") {
      mountNode = el("tr", { class: "inline-confirm-row" }, el("td", { colspan: "99" }, bar));
      host.after(mountNode);
    } else if (place === "append") {
      host.append(bar);
    } else if (place === "before") {
      host.before(bar);
    } else {
      host.after(bar);
    }
    const onKey = (ev) => {
      if (ev.key === "Escape" && activeInlineConfirm && activeInlineConfirm.bar === bar) {
        ev.preventDefault();
        ev.stopPropagation();
        closeInlineConfirm(false);
      }
    };
    activeInlineConfirm = { bar, mountNode, okBtn, trigger, resolve, onKey };
    okBtn.addEventListener("click", () => closeInlineConfirm(true));
    cancelBtn.addEventListener("click", () => closeInlineConfirm(false));
    document.addEventListener("keydown", onKey, true);
    okBtn.focus({ preventScroll: true });
  });
}

function hms(seconds) {
  if (seconds == null) return "";
  const s = Math.max(0, Math.floor(seconds));
  const pad = (n) => String(n).padStart(2, "0");
  return `${Math.floor(s / 3600)}:${pad(Math.floor(s % 3600 / 60))}:${pad(s % 60)}`;
}

// ---- 날짜·시각 ----
// 화면의 날짜·시각은 모두 이 함수로 만든다. 모양은 서버 설정(display_date_format·display_time_format)을 따르고 늘 Asia/Seoul이다
const DISPLAY_DATE_SHAPES = ["YYYY-MM-DD", "YYYY.MM.DD", "YYYY/MM/DD", "YY.MM.DD", "MM/DD", "M월 D일"];
const DISPLAY_TIME_SHAPES = ["HH:MM", "HH:MM:SS", "오전/오후 H:MM"];
const display = { date: "YYYY-MM-DD", time: "HH:MM" };
const KST_OFFSET_MS = 9 * 3600000;

function setDisplay(shapes) {
  if (shapes && DISPLAY_DATE_SHAPES.includes(shapes.date)) display.date = shapes.date;
  if (shapes && DISPLAY_TIME_SHAPES.includes(shapes.time)) display.time = shapes.time;
}

// value: ISO 문자열, 밀리초, Date, 또는 시간대 없는 한국 시각 문자열("YYYY-MM-DD HH:MM:SS", 다시보기 게시 날짜)
// opts: date(날짜, 기본 참), time(시각, 기본 참), seconds(초를 더함), shapes(설정 대신 쓸 모양. 설정 화면의 예시용)
function formatWhen(value, opts) {
  const { date = true, time = true, seconds = false, shapes = display } = opts || {};
  let ms;
  if (typeof value === "number") ms = value;
  else if (value instanceof Date) ms = value.getTime();
  else if (typeof value === "string" && /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?$/.test(value)) ms = Date.parse(value.replace(" ", "T") + "+09:00");
  else ms = Date.parse(value);
  if (value == null || value === "" || Number.isNaN(ms)) return "";
  const k = new Date(ms + KST_OFFSET_MS); // UTC 값으로 읽으면 한국 시각이다
  const pad = (n) => String(n).padStart(2, "0");
  const Y = k.getUTCFullYear(), M = k.getUTCMonth() + 1, D = k.getUTCDate();
  const h = k.getUTCHours(), mi = k.getUTCMinutes(), sec = k.getUTCSeconds();
  const days = {
    "YYYY-MM-DD": `${Y}-${pad(M)}-${pad(D)}`, "YYYY.MM.DD": `${Y}.${pad(M)}.${pad(D)}`, "YYYY/MM/DD": `${Y}/${pad(M)}/${pad(D)}`,
    "YY.MM.DD": `${pad(Y % 100)}.${pad(M)}.${pad(D)}`, "YY/MM/DD": `${pad(Y % 100)}/${pad(M)}/${pad(D)}`, "MM/DD": `${pad(M)}/${pad(D)}`, "M월 D일": `${M}월 ${D}일`,
  };
  const withSec = (text) => (seconds || shapes.time === "HH:MM:SS" ? `${text}:${pad(sec)}` : text);
  let clock;
  if (shapes.time === "오전/오후 H:MM") clock = `${h < 12 ? "오전" : "오후"} ${withSec(`${h % 12 || 12}:${pad(mi)}`)}`;
  else clock = withSec(`${pad(h)}:${pad(mi)}`);
  const parts = [];
  if (date) parts.push(days[shapes.date] || days["YYYY-MM-DD"]);
  if (time) parts.push(clock);
  return parts.join(" ");
}

function platformOf(id) {
  return platforms.find((p) => p.id === (id || defaultPlatform)) || platforms[0] || null;
}

// 지금 쓸 수 있는 플랫폼(켜야 쓰는 플랫폼이 꺼져 있으면 뺀다)
function usablePlatforms() {
  return platforms.filter((p) => p.enabled !== false);
}

function setBadge(node, on, onText, offText) {
  node.textContent = on ? onText : offText;
  node.className = on ? "badge ok" : "badge";
}

function lines(text) {
  return text.split("\n").map((x) => x.trim()).filter(Boolean);
}

function bytes(n) {
  if (n == null) return "";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return `${v.toFixed(i ? 1 : 0)} ${units[i]}`;
}

// ---- 줄 메뉴 ----
// 표의 줄을 오른쪽 클릭(휴대폰은 길게 누르기)해 여는 메뉴. 파일 탭과 다운로드 탭이 화면마다 하나씩 만든다.
//   const menu = createRowMenu("fm-menu");
//   menu.bindRow(tr, (x, y) => …)  // 오른쪽 클릭·길게 누르기. 단추·링크·입력 칸 위에서는 열지 않는다
//   menu.open(x, y, { title, items: [{ id, label, icon, sub, danger, disabled: "까닭"|false, run, group }], anchor: tr })
//   menu.close() / menu.isOpen() / menu.pressedRecently(): 길게 눌러 연 직후(그 뒤 따라오는 click·contextmenu를 무시한다)
const rowMenuPhone = typeof window.matchMedia === "function" ? window.matchMedia("(max-width: 640px)") : { matches: false };

function createRowMenu(id) {
  const node = el("div", { id, class: "fm-menu", role: "menu", hidden: true });
  let back = null;
  let anchor = null;
  let pressedAt = 0;
  let shownAt = 0; // 연 직후 늦게 도착한 스크롤 사건(관성 스크롤·줄을 화면에 맞춘 스크롤)으로 닫지 않게
  let ready = false;

  function close() {
    if (node.hidden) return;
    node.hidden = true;
    if (back) back.hidden = true;
    if (anchor) anchor.classList.remove("ctx");
    anchor = null;
  }

  function setup() {
    if (ready) return;
    ready = true;
    back = el("div", { class: "fm-sheetbg", hidden: true, onclick: close });
    document.body.append(back, node);
    document.addEventListener("mousedown", (ev) => { if (!node.hidden && !node.contains(ev.target)) close(); }, true);
    document.addEventListener("keydown", (ev) => {
      if (node.hidden) return;
      if (ev.key === "Escape") { close(); return; }
      if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
        ev.preventDefault();
        const list = [...node.querySelectorAll("button:not(:disabled)")];
        const i = list.indexOf(document.activeElement);
        const next = list[(i + (ev.key === "ArrowDown" ? 1 : list.length - 1)) % list.length];
        if (next) next.focus();
      }
    });
    window.addEventListener("resize", close);
    window.addEventListener("scroll", (ev) => {
      if (rowMenuPhone.matches || Date.now() - shownAt < 500 || (ev.target instanceof Element && ev.target.closest("dialog, .fm-menu"))) return;
      close();
    }, true);
  }

  function open(x, y, { title, items, anchor: tr }) {
    setup();
    close();
    if (!items || !items.length) return;
    const kids = title ? [el("div", { class: "hd", text: title })] : [];
    let group = null;
    for (const a of items) {
      if (group !== null && (a.group ?? 1) !== group) kids.push(el("hr"));
      group = a.group ?? 1;
      const off = a.disabled ? String(a.disabled) : "";
      const sub = off || a.sub || "";
      const b = el("button", { type: "button", role: "menuitem", class: a.danger ? "danger" : "", dataset: { action: a.id || "" } },
        el("span", { class: "ic", "aria-hidden": "true", text: a.icon || "" }), el("span", { text: a.label }), sub ? el("span", { class: "sub", text: sub }) : null);
      b.disabled = Boolean(off);
      b.addEventListener("click", () => { close(); a.run(); });
      kids.push(b);
    }
    node.replaceChildren(...kids);
    const phone = rowMenuPhone.matches;
    node.classList.toggle("sheet", phone);
    back.hidden = !phone;
    node.hidden = false;
    shownAt = Date.now();
    anchor = tr || null;
    if (anchor) anchor.classList.add("ctx");
    if (!phone) {
      const w = node.offsetWidth, h = node.offsetHeight;
      node.style.left = `${Math.max(8, Math.min(x, innerWidth - w - 8))}px`;
      node.style.top = `${Math.max(8, Math.min(y, innerHeight - h - 8))}px`;
    } else { node.style.left = ""; node.style.top = ""; }
    const first = node.querySelector("button:not(:disabled)");
    if (first) first.focus({ preventScroll: true });
  }

  function bindRow(tr, onOpen, { touchButton } = {}) {
    tr.addEventListener("contextmenu", (ev) => {
      ev.preventDefault();
      if (Date.now() - pressedAt < 700) return; // 길게 누르기로 이미 열었다(안드로이드는 contextmenu도 낸다)
      onOpen(ev.clientX, ev.clientY);
    });
    // 휴대폰: 길게 누르면 메뉴(iOS는 contextmenu를 내지 않는다)
    let press = null;
    tr.addEventListener("touchstart", (ev) => {
      const control = ev.target.closest("button, a, input, select, textarea");
      if (ev.touches.length !== 1 || (control && control !== touchButton)) return;
      const t = ev.touches[0];
      const x = t.clientX, y = t.clientY;
      press = setTimeout(() => {
        press = null;
        onOpen(x, y);
        pressedAt = Date.now();
      }, 550);
    }, { passive: true });
    const stop = () => { if (press) { clearTimeout(press); press = null; } };
    tr.addEventListener("touchmove", stop, { passive: true });
    tr.addEventListener("touchend", stop);
    tr.addEventListener("touchcancel", stop);
  }

  return { open, close, bindRow, isOpen: () => !node.hidden, pressedRecently: () => Date.now() - pressedAt < 700, node };
}

// ---- 화면 등록 ----
// 화면별 파일(views/*.js, 켜진 확장의 파일)이 불러와질 때 자기 화면을 등록한다. 뼈대는 이 표로만 화면을 안다.
//   registerView(이름, { load, tick, bind, leave, enter, hash, fromHash, ownsDisk, viewOnly })
//   load(): 화면을 열 때 읽기 / tick(): 주기 갱신(없으면 갱신하지 않음) / bind(): 시작할 때 한 번(로그인한 화면만)
//   leave(next): 다른 화면으로 가기 전(거짓이면 머문다) / enter(again): 열기 전(거짓이면 다시 읽지 않는다)
//   hash(): 주소의 #뒤 / fromHash(part, viaHashChange): #이름/part로 열 때 / hashChange(part): 그 화면에 있는 채 #이 바뀔 때
//   ownsDisk: 그 화면이 여유 공간을 함께 갱신한다. 보기 전용 모드에서 여는 탭은 역할별 시작 규격이 정한다
const VIEWS = {};
const ROLE_BOOT = new Map();

function registerRoleBoot(role, spec) {
  ROLE_BOOT.set(role, spec);
}
let extensionsInfo = null; // GET /api/extensions(로그인한 화면만)
const BACKGROUND = []; // 화면과 상관없이 주기마다 하는 일 [{ fn, viewOnly }]

function registerView(name, spec) {
  VIEWS[name] = spec;
}

function registerBackground(fn, options = {}) {
  BACKGROUND.push({ fn, viewOnly: Boolean(options.viewOnly) });
}

let navSeq = 0;

async function show(view, opts = {}) {
  const from = VIEWS[currentView];
  const trigger = opts.trigger || document.querySelector(`.tab[data-view="${view}"]`) || view;
  if (currentView !== view && !viewOnly && from && from.leave && hasInlineConfirmFor(trigger)) {
    activeInlineConfirm.okBtn.focus({ preventScroll: true });
    return;
  }
  const mySeq = ++navSeq;
  // 설정에 저장하지 않은 변경이 있으면 다른 메뉴로 가기 전에 확인을 받는다
  if (currentView !== view && !viewOnly && from && from.leave) {
    const res = from.leave(view, trigger);
    const ok = (res && typeof res.then === "function") ? await res : res;
    if (!ok || mySeq !== navSeq) {
      if (currentView !== view) {
        const cur = VIEWS[currentView];
        history.replaceState(null, "", (viewOnly ? "?view=1" : location.pathname) + (cur.hash ? cur.hash() : `#${currentView}`));
      }
      return;
    }
  }
  cancelInlineConfirm();
  const again = currentView === view;
  currentView = view;
  document.body.dataset.view = view;
  let activeTab = null;
  for (const tab of document.querySelectorAll(".tab")) {
    const on = tab.dataset.view === view;
    tab.setAttribute("aria-selected", String(on));
    if (on) activeTab = tab;
  }
  scrollTabIntoView(activeTab);
  for (const section of document.querySelectorAll(".view")) section.hidden = section.id !== `view-${view}`;
  const spec = VIEWS[view];
  history.replaceState(null, "", (viewOnly ? "?view=1" : location.pathname) + (spec.hash ? spec.hash() : `#${view}`));
  if (spec.enter && spec.enter(again) === false) return; // 고치던 값을 다시 읽어 덮지 않는다
  return spec.load();
}

// 주소의 #메뉴 또는 #settings/탭을 읽는다(새로고침·링크로 연 경우)
function viewFromHash() {
  const [view, ...rest] = location.hash.slice(1).split("/");
  const part = rest.join("/");
  if (VIEWS[view] && VIEWS[view].fromHash) VIEWS[view].fromHash(part);
  return view;
}

function tick() {
  if (document.hidden) return;
  const spec = VIEWS[currentView];
  if (spec && spec.tick) spec.tick();
  for (const job of BACKGROUND) if (!viewOnly || job.viewOnly) job.fn(spec);
}

// 색 구성: 자동(브라우저 설정) → 밝게 → 어둡게. 선택은 이 브라우저에만 저장한다
const THEMES = [["auto", "색: 자동"], ["light", "색: 밝게"], ["dark", "색: 어둡게"]];

function currentTheme() {
  const t = document.documentElement.dataset.theme;
  return t === "light" || t === "dark" ? t : "auto";
}

function applyTheme(theme) {
  if (theme === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  try {
    if (theme === "auto") localStorage.removeItem("lr-theme"); else localStorage.setItem("lr-theme", theme);
  } catch (e) { /* 저장하지 못해도 이번 화면에는 적용한다 */ }
  showThemeButton(theme);
}

// 글자 대신 그림. 지금 상태는 접근성 이름과 풍선 도움말("색: 어둡게" 등)로 둔다
function showThemeButton(theme) {
  const button = $("theme");
  const label = THEMES.find((x) => x[0] === theme)[1];
  button.dataset.state = theme;
  button.setAttribute("aria-label", label);
  button.title = label;
}

// 탭 줄이 넘칠 때만 좌우 스크롤 단추를 보이고, 고른 탭을 보이는 곳으로 옮긴다
function updateTabsScroll() {
  const nav = document.querySelector(".tabs");
  const wrap = document.querySelector(".tabs-wrap");
  if (!nav || !wrap || typeof nav.scrollWidth !== "number" || typeof wrap.clientWidth !== "number") return false;
  const prev = wrap.querySelector(".tabs-scroll.prev");
  const next = wrap.querySelector(".tabs-scroll.next");
  const wrapped = typeof getComputedStyle === "function" && getComputedStyle(nav).overflowX === "visible";
  const overflows = !wrapped && nav.scrollWidth > wrap.clientWidth + 1;
  const hidePrev = !(overflows && nav.scrollLeft > 1);
  const hideNext = !(overflows && nav.scrollLeft < nav.scrollWidth - nav.clientWidth - 1);
  let changed = false;
  if (prev && prev.hidden !== hidePrev) { prev.hidden = hidePrev; changed = true; }
  if (next && next.hidden !== hideNext) { next.hidden = hideNext; changed = true; }
  return changed;
}

function scrollTabIntoView(tab) {
  if (!tab) return;
  const nav = document.querySelector(".tabs");
  if (!nav || typeof nav.scrollWidth !== "number") return;
  updateTabsScroll();
  if (nav.scrollWidth > nav.clientWidth + 1 && typeof tab.scrollIntoView === "function") {
    tab.scrollIntoView({ inline: "nearest", block: "nearest" });
    if (updateTabsScroll()) tab.scrollIntoView({ inline: "nearest", block: "nearest" });
  }
  updateTabsScroll();
}

function bindTabsScroll() {
  const nav = document.querySelector(".tabs");
  const wrap = document.querySelector(".tabs-wrap");
  if (!nav || !wrap || typeof nav.scrollWidth !== "number") return;
  const prev = wrap.querySelector(".tabs-scroll.prev");
  const next = wrap.querySelector(".tabs-scroll.next");
  const step = () => Math.max(120, Math.round(nav.clientWidth * 0.65));
  if (prev) prev.addEventListener("click", () => { nav.scrollBy({ left: -step(), behavior: "smooth" }); });
  if (next) next.addEventListener("click", () => { nav.scrollBy({ left: step(), behavior: "smooth" }); });
  nav.addEventListener("scroll", updateTabsScroll, { passive: true });
  window.addEventListener("resize", () => scrollTabIntoView(nav.querySelector('.tab[aria-selected="true"]')));
  if (typeof ResizeObserver === "function") {
    const ro = new ResizeObserver(updateTabsScroll);
    ro.observe(wrap);
    ro.observe(nav);
  }
  if (typeof MutationObserver === "function") {
    const mo = new MutationObserver(updateTabsScroll);
    mo.observe(nav, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["hidden", "class"] });
  }
  nav.addEventListener("wheel", (ev) => {
    if (nav.scrollWidth <= nav.clientWidth + 1 || ev.ctrlKey || ev.shiftKey) return;
    if (Math.abs(ev.deltaY) <= Math.abs(ev.deltaX)) return;
    ev.preventDefault();
    nav.scrollLeft += ev.deltaY;
  }, { passive: false });
  updateTabsScroll();
}

// ---- 잘린 글자 풍선 도움말 ----
// 화면마다 title을 붙이지 않고 문서 하나의 mouseover 처리로 전체 글자를 보인다.
// 원래 title이 있는 요소(와 그 안쪽)는 건드리지 않고, 스스로 넣은 title만 표시해 갱신·제거한다.
const AUTO_TITLE_ATTR = "data-auto-title";
const ELLIPSIS_DEPTH = 4;
let ellipsisBound = false;

function _hasOwnTitle(node) {
  return node.hasAttribute("title") && (!node.hasAttribute(AUTO_TITLE_ATTR) || node.getAttribute("title") !== node.getAttribute(AUTO_TITLE_ATTR));
}

function updateEllipsisTitle(target) {
  let node = target instanceof Element ? target : (target && target.parentElement);
  if (!node) return;
  for (let cur = node; cur; cur = cur.parentElement) {
    if (_hasOwnTitle(cur)) return;
  }
  for (let depth = 0; node && depth < ELLIPSIS_DEPTH; depth += 1, node = node.parentElement) {
    const style = getComputedStyle(node);
    const isAuto = node.hasAttribute(AUTO_TITLE_ATTR) && node.getAttribute("title") === node.getAttribute(AUTO_TITLE_ATTR);
    if (style.textOverflow === "ellipsis" && node.scrollWidth > node.clientWidth) {
      const text = (node.textContent || "").trim();
      if (text) {
        if (node.getAttribute("title") !== text) node.setAttribute("title", text);
        if (node.getAttribute(AUTO_TITLE_ATTR) !== text) node.setAttribute(AUTO_TITLE_ATTR, text);
        return;
      }
    }
    if (isAuto) {
      node.removeAttribute("title");
      node.removeAttribute(AUTO_TITLE_ATTR);
    } else if (node.hasAttribute(AUTO_TITLE_ATTR) && !node.hasAttribute("title")) {
      node.removeAttribute(AUTO_TITLE_ATTR);
    }
  }
}

function bindEllipsisTitles() {
  if (ellipsisBound) return;
  ellipsisBound = true;
  document.addEventListener("mouseover", (ev) => updateEllipsisTitle(ev.target));
}

function bindCommon() {
  showThemeButton(currentTheme());
  $("theme").addEventListener("click", () => {
    const i = THEMES.findIndex((x) => x[0] === currentTheme());
    applyTheme(THEMES[(i + 1) % THEMES.length][0]);
  });
  bindEllipsisTitles();
  bindTabsScroll();
  for (const spec of Object.values(VIEWS)) if (spec.bindCommon) spec.bindCommon();
}

async function bootViewOnly(guide, spec) {
  // 보기 전용: 역할이 허용한 탭만 열고 로그아웃은 숨긴다.
  viewOnly = true;
  const tabs = spec.viewOnlyTabs.filter((name) => VIEWS[name]);
  document.body.classList.add("view-only");
  $("view-only-text").textContent = guide;
  $("view-only-banner").hidden = false;
  for (const tab of document.querySelectorAll(".tab")) {
    tab.hidden = !tabs.includes(tab.dataset.view);
    if (!tab.hidden) tab.addEventListener("click", () => show(tab.dataset.view));
  }
  $("logout").hidden = true;
  $("who").textContent = "보기 전용";
  bindCommon();
  const first = location.hash.slice(1);
  const opening = show(tabs.includes(first) ? first : spec.firstView);
  if (spec.waitForFirstLoad) await opening;
  timer = setInterval(async () => {
    if (document.hidden) return;
    const m = await fetch(lrHub("/api/mode"), { credentials: "same-origin" }).then((r) => r.json()).catch(() => null);
    if (m && m.mode !== "view") { location.replace(lrHub("/login")); return; } // 계정이 생기면 로그인으로
    tick();
  }, REFRESH_MS);
}

function applyPasswordRule(rule) {
  // 비밀번호 규칙의 숫자는 서버 상수 하나에서 받는다
  if (!rule) return;
  for (const node of document.querySelectorAll("[data-pw-rule]")) node.textContent = rule.text;
  for (const input of document.querySelectorAll("[data-pw-input]")) { input.minLength = rule.min; input.maxLength = rule.max; }
}

// 켜진 확장이 등록한 위쪽 탭과 설정 묶음의 자리를 만든다(내용은 그 확장의 스크립트가 채운다)
function addExtensionPlaces(ui) {
  if (!ui || !((ui.tabs || []).length || (ui.groups || []).length)) return;
  const nav = document.querySelector(".tabs");
  const main = document.querySelector("main");
  for (const tab of (ui && ui.tabs) || []) {
    if (!VIEWS[tab.view] || $(`view-${tab.view}`)) continue;
    nav.append(el("button", { class: "tab", role: "tab", text: tab.label, dataset: { view: tab.view, ext: tab.ext } }));
    main.append(el("section", { id: `view-${tab.view}`, class: "view", hidden: true, dataset: { ext: tab.ext } }));
  }
  for (const group of (ui && ui.groups) || []) {
    const panel = $(`spanel-${group.subtab}`);
    if (!panel || $(`ext-group-${group.id}`)) continue;
    panel.append(el("section", { id: `ext-group-${group.id}`, class: "panel", dataset: { ext: group.ext } },
      el("h2", { text: group.title })));
  }
}

function hubPrefix() {
  const node = $("lr-prefix");
  return String((node && node.getAttribute("content")) || "");
}

// 물린 플랫폼 화면은 허브 /api/mode의 display 대신 자기 설정의 날짜·시각 모양을 받아 쓴다
async function loadAttachedDisplay() {
  if (!hubPrefix()) return;
  try {
    const data = await api("GET", "/api/display", undefined, { own401: true });
    if (data && data.display) setDisplay(data.display);
  } catch (e) { /* 실패하면 /api/mode의 값을 그대로 쓴다 */ }
}

// 물린 플랫폼 화면 위쪽에 허브의 홈과 다른 플랫폼으로 옮겨 가는 전환 줄을 그린다
async function loadPlatformSwitcher() {
  const prefix = hubPrefix();
  if (!prefix) return;
  try {
    const resp = await fetch(lrHub("/api/platforms"), { credentials: "same-origin" });
    if (!resp.ok) return;
    const data = await resp.json().catch(() => null);
    const list = data && Array.isArray(data.platforms) ? data.platforms : null;
    if (!list) return;
    const topbar = document.querySelector(".topbar");
    if (!topbar) return;
    const old = document.querySelector("nav.platform-switcher"); // 화면 문서에 없는, 여기서 만드는 요소다
    if (old) old.remove();
    const nav = el("nav", { id: "platform-switcher", class: "platform-switcher", "aria-label": "플랫폼 전환" },
      el("a", { class: "switcher-link", href: lrHub("/"), text: "홈" }));
    for (const p of list) {
      const target = String(p.prefix || "");
      const label = String(p.name || p.id || "");
      if (!label) continue;
      if (target === prefix) {
        nav.append(el("span", { class: "switcher-current", "aria-current": "page", text: label }));
      } else if (p.open !== false && /^\/p\/[a-z][a-z0-9_]{0,31}$/.test(target)) {
        nav.append(el("a", { class: "switcher-link", href: `${target}/`, text: label }));
      }
    }
    topbar.before(nav);
  } catch (e) { /* 읽기에 실패하면 줄을 그리지 않는다 */ }
}

async function preparePlatform(isViewOnly) {
  await Promise.all([loadAttachedDisplay(), loadPlatformSwitcher()]);
  if (isViewOnly || platformOff) return;
  const info = await api("GET", "/api/platforms");
  platforms = Array.isArray(info.platforms) ? info.platforms : [];
  defaultPlatform = info.default || (platforms[0] && platforms[0].id) || null;
  // 확장 목록(설정 > 일반의 공통·플랫폼별 탭)과 켜진 확장의 탭·설정 묶음 자리
  extensionsInfo = await api("GET", "/api/extensions");
  addExtensionPlaces(extensionsInfo && extensionsInfo.ui);
}

const VIEW_ONLY_TABS = ["channels", "history"];
const PLATFORM_BOOT = {
  firstView: "channels",
  viewOnlyTabs: VIEW_ONLY_TABS,
  prepare: preparePlatform,
};

async function boot() {
  const spec = ROLE_BOOT.get(document.body.dataset.role) || PLATFORM_BOOT;
  currentView = spec.firstView;
  const mode = await fetch(lrHub("/api/mode"), { credentials: "same-origin" }).then((r) => r.json());
  setDisplay(mode.display); // 첫 화면을 그리기 전에 화면 모양을 받는다
  if (mode.mode === "view") {
    if (spec.prepare) await spec.prepare(true);
    if (!platformOff) await bootViewOnly(mode.guide, spec);
    return;
  }
  applyPasswordRule(mode.password);
  const session = await rawApi("GET", lrHub("/api/session"));
  csrf = session.csrf;
  $("who").textContent = session.username;
  if (session.version) { $("app-version").textContent = `v${session.version}`; $("app-version").hidden = false; } //
  if (spec.prepare) await spec.prepare(false);
  if (platformOff) return;
  for (const spec of Object.values(VIEWS)) if (spec.bind) spec.bind(); // 화면마다 단추·폼을 묶는다(등록 순서)

  for (const tab of document.querySelectorAll(".tab")) tab.addEventListener("click", (ev) => show(tab.dataset.view, { trigger: ev.currentTarget }));
  $("logout").addEventListener("click", async () => { await act(() => rawApi("POST", lrHub("/api/logout"))); goLogin(); });
  bindCommon();

  const first = viewFromHash();
  const opening = show(VIEWS[first] ? first : spec.firstView);
  if (spec.waitForFirstLoad) await opening;
  // 주소창에서 #settings/알림처럼 바꾸면 그 화면(과 그 안의 탭)으로 간다
  window.addEventListener("hashchange", async () => {
    const [view, ...rest] = location.hash.slice(1).split("/");
    const part = rest.join("/");
    const spec = VIEWS[view];
    if (!spec) return;
    if (view === currentView) {
      if (spec.hashChange) await spec.hashChange(part);
    } else {
      if (spec.fromHash) spec.fromHash(part, true);
      await show(view, { trigger: `hash:${view}/${part}` });
    }
  });
  timer = setInterval(tick, REFRESH_MS);
}

// ---- 화면별 파일 불러오기 ----
// 서버가 index.html의 meta(lr-scripts·lr-styles)에 적어 준 순서대로 불러온다. 하나라도 받지 못하거나 도중에 오류가 나면
// boot.js가 시작 실패 안내를 보인다. 번들 도구는 쓰지 않는다
function metaList(id) {
  const node = $(id);
  return String((node && node.getAttribute("content")) || "").split(/\s+/).filter(Boolean);
}

function loadScript(src) {
  return new Promise((resolve, reject) => {
    const node = document.createElement("script");
    node.src = src;
    node.async = false;
    node.onload = () => resolve();
    node.onerror = () => reject(new Error(`화면 스크립트를 받지 못했습니다: ${src}`));
    document.head.appendChild(node);
  });
}

async function start() {
  for (const href of metaList("lr-styles")) document.head.appendChild(el("link", { rel: "stylesheet", href: lrUrl(href) }));
  // 불러온 파일이 맨 위에서 오류를 내면(이전 빌드의 파일 등) 거기서 멈춘다. 안내는 boot.js가 이미 띄웠다
  let loadError = null;
  const onError = (event) => { loadError = loadError || event.error || new Error(event.message); };
  window.addEventListener("error", onError);
  try {
    for (const src of metaList("lr-scripts")) {
      await loadScript(lrUrl(src));
      if (loadError) throw loadError;
    }
  } finally {
    window.removeEventListener("error", onError);
  }
  try {
    await boot();
  } catch (e) {
    if (!platformOff || e.status !== 409 || e.data?.code !== "platform_off") throw e;
  }
}

// 시작이 실패하면 boot.js가 본문 자리에 고정 안내를 보인다. 오류 내용은 콘솔에만 남긴다
if (window.lrBoot) window.lrBoot.run(start);
else start().catch((e) => console.error("화면을 시작하지 못했다", e));
