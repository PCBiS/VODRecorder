"use strict";
// 파일 관리자 화면. 뼈대(app.js)의 공통 함수를 쓰고 registerView로 자기 화면을 등록한다.
// 오른쪽 클릭 메뉴(휴대폰은 길게 누르기·⋯로 여는 아래 시트), 이름 변경·이동·삭제·새 폴더 창,
// 확장이 메뉴 항목·열·행 꼬리표를 더하는 자리(window.lrFiles).

// 파일 관리자 요청의 필드 이름. 서버의 files.FIELDS와 같아야 한다(시험이 확인한다)
const FILE_FIELDS = {"list": ["root", "path"], "download": ["root", "path"], "mkdir": ["root", "path", "name"], "rename": ["root", "path", "new_name"], "move": ["root", "paths", "dest_root", "dest_path"], "delete": ["root", "paths", "mode"]};

// ---- 파일 관리자 (FM) ----
let fmInfo = null;
let fmRoot = null;
let fmPath = "";
let fmEntries = [];
let fmAnchor = null; // Shift로 범위를 고를 때의 시작
let fmMenuAt = 0;
let fmMenuOpenedAt = 0; // 연 직후 늦게 도착한 스크롤 사건(관성 스크롤·행을 화면에 맞춘 스크롤)으로 닫지 않게
const fmSel = new Set(); // 고른 항목의 path
const fmRows = new Map(); // path → { tr, entry, cells, extra }
const FM_ACTIONS = [];
const FM_COLUMNS = [];
const FM_DECOR = [];
const FM_LISTED = [];
const FM_VIEW = [];
const FM_DELETE_NOTES = [];
const FM_LOCKED = "녹화·마무리·다운로드 등으로 쓰는 중인 파일이나 그 파일이 든 폴더입니다";
// 좁은 화면(휴대폰)인지. matchMedia가 없는 환경(화면 시작 시험)에서는 넓은 화면으로 본다
const fmPhone = typeof window.matchMedia === "function" ? window.matchMedia("(max-width: 640px)") : { matches: false };

function fileBody(op, values) {
  const body = {};
  for (const key of FILE_FIELDS[op]) body[key] = values[key];
  return body;
}

function fmTry(fn, ...args) {
  try { return fn(...args); } catch (e) { console.error(e); return null; } // 확장 하나의 오류로 파일 화면이 멈추지 않게
}

function fmWritable() { return Boolean(fmInfo) && !fmInfo.readonly; }
function fmRootInfo(key) { return fmInfo ? fmInfo.roots.find((r) => r.key === key) : null; }
function fmContext() { return { root: fmRoot, path: fmPath, entries: fmEntries, info: fmInfo }; }
function fmSelected() { return fmEntries.filter((e) => fmSel.has(e.path)); }
function fmGo(path) { fmPath = path; fmSel.clear(); listFiles(); }

async function loadFiles() {
  for (const fn of FM_VIEW) fmTry(fn, fmContext()); // 파일 관리자가 꺼져 있어도 확장의 위쪽 요약은 그린다
  let info = null;
  let why = "";
  try { info = await api("GET", "/api/files/roots"); } catch (e) { why = e.message; }
  const usable = Boolean(info) && info.roots.length > 0;
  $("fm-panel").hidden = !info;
  $("fm-tablewrap").hidden = !usable;
  if (!info) {
    fmInfo = null; fmEntries = []; fmSel.clear(); $("fm-body").replaceChildren();
    $("files-note").textContent = `파일 관리자를 쓸 수 없습니다(${why}). 설정에서 켜십시오`;
    return;
  }
  fmInfo = info;
  const select = $("fm-root");
  select.replaceChildren(...info.roots.map((r) => el("option", { value: r.key, text: r.label })));
  if (!usable) { $("files-note").textContent = "허용 루트가 없습니다"; $("fm-body").replaceChildren(); return; }
  if (!info.roots.some((r) => r.key === fmRoot)) { fmRoot = info.roots[0].key; fmPath = ""; fmSel.clear(); }
  select.value = fmRoot;
  $("files-note").textContent = info.readonly ? "읽기 전용" : info.delete_mode === "trash" ? "삭제하면 휴지통(.trash)으로 옮깁니다" : "삭제하면 완전히 지웁니다";
  for (const b of document.querySelectorAll("#view-files [data-write]")) b.hidden = info.readonly;
  await listFiles(true);
}

async function listFiles(keepSel) {
  closeFileMenu();
  if (!fmInfo) return;
  const root = fmRootInfo(fmRoot);
  $("fm-usage").textContent = root && root.usage ? `여유 ${bytes(root.usage.free)} / 전체 ${bytes(root.usage.total)}` : "";
  const q = new URLSearchParams(fileBody("list", { root: fmRoot, path: fmPath }));
  const data = await act(() => api("GET", `/api/files/list?${q}`));
  if (!data) return;
  if (!keepSel || data.path !== fmPath) fmSel.clear();
  fmPath = data.path;
  fmEntries = data.entries;
  for (const p of [...fmSel]) if (!fmEntries.some((e) => e.path === p)) fmSel.delete(p);
  const crumbs = [el("button", { type: "button", text: root ? root.label : "/", onclick: () => fmGo("") })];
  let acc = "";
  for (const part of fmPath ? fmPath.split("/") : []) {
    acc = acc ? `${acc}/${part}` : part;
    const target = acc;
    crumbs.push(el("span", { text: "/" }), el("button", { type: "button", text: part, onclick: () => fmGo(target) }));
  }
  $("fm-crumbs").replaceChildren(...crumbs);
  fmRenderHead();
  fmRenderRows();
  for (const fn of FM_LISTED) fmTry(fn, fmContext());
}

function fmRenderHead() {
  const all = $("fm-all");
  $("fm-headrow").replaceChildren(el("th", { class: "check-col" }, all), el("th", { text: "이름" }),
    ...FM_COLUMNS.map((c) => el("th", { class: c.className || "", text: c.label })),
    el("th", { text: "크기" }), el("th", { class: "fm-wide", text: "수정" }), el("th", { class: "fm-more-col", "aria-label": "메뉴" }));
}

function fmRenderRows() {
  fmRows.clear();
  const body = $("fm-body");
  if (!fmEntries.length) {
    body.replaceChildren(el("tr", {}, el("td", { colspan: String(5 + FM_COLUMNS.length), class: "muted", text: "비어 있습니다." })));
  } else body.replaceChildren(...fmEntries.map(fmRow));
  fmSyncSel();
}

function fmRow(e) {
  const box = el("input", { type: "checkbox", "aria-label": `${e.name} 선택` });
  box.addEventListener("change", () => { if (box.checked) fmSel.add(e.path); else fmSel.delete(e.path); fmAnchor = e.path; fmSyncSel(); });
  const name = e.type === "dir"
    ? el("button", { type: "button", class: "linklike", text: `${e.name}/`, onclick: () => fmGo(e.path) })
    : el("span", { class: "fm-name", text: e.name });
  const extra = el("div", { class: "fm-extra" });
  const nameCell = el("td", { class: "file" }, name, e.symlink ? el("span", { class: "muted", text: " (링크)" }) : null,
    e.locked ? el("span", { class: "lock", text: " 잠김" }) : null, extra);
  const cells = FM_COLUMNS.map((c) => el("td", { class: c.className || "" }));
  const more = el("button", { type: "button", class: "fm-more", text: "⋯", "aria-label": `${e.name} 메뉴`, "aria-haspopup": "menu" });
  more.addEventListener("click", () => {
    if (!fmSel.has(e.path)) fmPickOnly(e.path);
    const r = more.getBoundingClientRect();
    openFileMenu(r.right, r.bottom, e.path);
  });
  const tr = el("tr", { dataset: { entry: e.name } }, el("td", { class: "check-col" }, box), nameCell, ...cells,
    el("td", { class: "num", text: e.type === "file" ? bytes(e.size) : "" }),
    el("td", { class: "num fm-wide", text: formatWhen(e.mtime * 1000) }),
    el("td", { class: "fm-more-col" }, more));
  tr.addEventListener("click", (ev) => {
    if (ev.target.closest("button, a, input") || Date.now() - fmMenuAt < 700) return;
    if (ev.shiftKey && fmAnchor) {
      const a = fmEntries.findIndex((x) => x.path === fmAnchor);
      const b = fmEntries.findIndex((x) => x.path === e.path);
      if (a >= 0 && b >= 0) { for (const x of fmEntries.slice(Math.min(a, b), Math.max(a, b) + 1)) fmSel.add(x.path); fmSyncSel(); return; }
    }
    if (ev.ctrlKey || ev.metaKey) { if (fmSel.has(e.path)) fmSel.delete(e.path); else fmSel.add(e.path); fmAnchor = e.path; fmSyncSel(); return; }
    fmPickOnly(e.path);
  });
  tr.addEventListener("dblclick", (ev) => { if (e.type === "dir" && !ev.target.closest("input")) fmGo(e.path); });
  tr.addEventListener("contextmenu", (ev) => {
    ev.preventDefault();
    if (Date.now() - fmMenuAt < 700) return; // 길게 누르기로 이미 열었다(안드로이드는 contextmenu도 낸다)
    if (!fmSel.has(e.path)) fmPickOnly(e.path);
    openFileMenu(ev.clientX, ev.clientY, e.path);
  });
  // 휴대폰: 길게 누르면 메뉴(iOS는 contextmenu를 내지 않는다)
  let press = null;
  tr.addEventListener("touchstart", (ev) => {
    if (ev.touches.length !== 1 || ev.target.closest("button, a, input")) return;
    const t = ev.touches[0];
    const x = t.clientX, y = t.clientY;
    press = setTimeout(() => {
      press = null;
      if (!fmSel.has(e.path)) fmPickOnly(e.path);
      openFileMenu(x, y, e.path);
      fmMenuAt = Date.now();
    }, 550);
  }, { passive: true });
  const stop = () => { if (press) { clearTimeout(press); press = null; } };
  tr.addEventListener("touchmove", stop, { passive: true });
  tr.addEventListener("touchend", stop);
  tr.addEventListener("touchcancel", stop);
  const row = { tr, entry: e, cells, extra, box };
  fmRows.set(e.path, row);
  fmDecorate(row);
  return tr;
}

function fmDecorate(row) {
  FM_COLUMNS.forEach((c, i) => {
    const out = fmTry(c.render, row.entry);
    row.cells[i].replaceChildren(...(out == null ? [] : [].concat(out).filter((x) => x != null)));
  });
  const tags = FM_DECOR.flatMap((fn) => [].concat(fmTry(fn, row.entry) || [])).filter((x) => x != null);
  row.extra.replaceChildren(...tags);
  row.extra.hidden = !tags.length;
}

function fmPickOnly(path) {
  fmSel.clear();
  fmSel.add(path);
  fmAnchor = path;
  fmSyncSel();
}

function fmSyncSel() {
  for (const [path, row] of fmRows) {
    const on = fmSel.has(path);
    row.box.checked = on;
    row.tr.classList.toggle("sel", on);
  }
  const n = fmSel.size;
  $("fm-all").checked = n > 0 && n === fmEntries.length;
  $("fm-selinfo").textContent = n
    ? `${n}개 고름. 오른쪽 클릭하거나 ⋯을 누르면 고른 것 모두에 적용합니다`
    : "항목을 오른쪽 클릭하면 메뉴가 열립니다(휴대폰은 길게 누르거나 ⋯)";
}

// ---- 오른쪽 클릭 메뉴 ----
// 항목: { id, label(문자열|items→문자열), icon, order, group, danger, write, visible(items), enabled(items)→true|이유, sub(items), run(items, ctx) }
function fmCoreActions() {
  const locked = (items) => items.some((x) => x.locked);
  return [
    { id: "open", label: "열기", icon: "▸", order: 5, group: 0, visible: (items) => items.length === 1 && items[0].type === "dir", run: (items) => fmGo(items[0].path) },
    { id: "download", label: "다운로드", icon: "↓", order: 20, group: 1,
      enabled: (items) => items.length !== 1 ? "하나씩 내려받습니다" : items[0].type !== "file" ? "폴더는 내려받지 않습니다" : true,
      run: (items) => {
        const a = el("a", { href: `/api/files/download?${new URLSearchParams(fileBody("download", { root: fmRoot, path: items[0].path }))}`, download: "" });
        document.body.append(a); a.click(); a.remove();
      } },
    { id: "rename", label: "이름 변경", icon: "✎", order: 30, group: 1, write: true,
      enabled: (items) => items.length !== 1 ? "하나만 고르십시오" : locked(items) ? FM_LOCKED : true, run: (items) => fmRenameDialog(items[0]) },
    { id: "move", label: "이동…", icon: "→", order: 40, group: 1, write: true,
      enabled: (items) => locked(items) ? FM_LOCKED : true, run: (items) => fmMoveDialog(items) },
    { id: "delete", label: "삭제", icon: "✕", order: 90, group: 2, write: true, danger: true,
      enabled: (items) => locked(items) ? FM_LOCKED : true,
      sub: () => fmInfo && fmInfo.delete_mode === "trash" ? "휴지통(.trash)으로 옮깁니다" : "완전히 지웁니다",
      run: (items) => fmDeleteDialog(items) },
  ];
}

let fmMenu = null;
let fmSheetBg = null;

function openFileMenu(x, y, anchorPath) {
  closeFileMenu();
  const items = fmSelected();
  if (!items.length) return;
  const ctx = fmContext();
  const actions = [...FM_ACTIONS, ...fmCoreActions()]
    .filter((a) => !a.visible || fmTry(a.visible, items, ctx))
    .sort((a, b) => (a.group ?? 1) - (b.group ?? 1) || (a.order ?? 50) - (b.order ?? 50));
  const kids = [el("div", { class: "hd", text: items.length === 1 ? items[0].name + (items[0].type === "dir" ? "/" : "") : `${items.length}개 고름` })];
  let group = null;
  for (const a of actions) {
    if (group !== null && (a.group ?? 1) !== group) kids.push(el("hr"));
    group = a.group ?? 1;
    let state = a.write && !fmWritable() ? "읽기 전용입니다" : a.enabled ? fmTry(a.enabled, items, ctx) : true;
    if (state == null) state = "쓸 수 없습니다";
    const on = state === true;
    const label = typeof a.label === "function" ? fmTry(a.label, items, ctx) : a.label;
    const sub = on ? (a.sub ? fmTry(a.sub, items, ctx) : "") : String(state);
    const b = el("button", { type: "button", role: "menuitem", class: a.danger ? "danger" : "", dataset: { action: a.id } },
      el("span", { class: "ic", "aria-hidden": "true", text: a.icon || "" }), el("span", { text: label }), sub ? el("span", { class: "sub", text: sub }) : null);
    b.disabled = !on;
    b.addEventListener("click", () => { closeFileMenu(); fmTry(a.run, items, ctx); });
    kids.push(b);
  }
  fmMenu.replaceChildren(...kids);
  const phone = fmPhone.matches;
  fmMenu.classList.toggle("sheet", phone);
  fmSheetBg.hidden = !phone;
  fmMenu.hidden = false;
  fmMenuOpenedAt = Date.now();
  const row = fmRows.get(anchorPath);
  if (row) row.tr.classList.add("ctx");
  if (!phone) {
    const w = fmMenu.offsetWidth, h = fmMenu.offsetHeight;
    fmMenu.style.left = `${Math.max(8, Math.min(x, innerWidth - w - 8))}px`;
    fmMenu.style.top = `${Math.max(8, Math.min(y, innerHeight - h - 8))}px`;
  } else { fmMenu.style.left = ""; fmMenu.style.top = ""; }
  const first = fmMenu.querySelector("button:not(:disabled)");
  if (first) first.focus({ preventScroll: true });
}

function closeFileMenu() {
  if (!fmMenu || fmMenu.hidden) return;
  fmMenu.hidden = true;
  fmSheetBg.hidden = true;
  for (const t of document.querySelectorAll("#fm-body tr.ctx")) t.classList.remove("ctx");
}

// ---- 창 ----
// fmDialog({ title, body: [노드], ok: "글자", danger, onOk }) → 확인으로 닫히면 true. onOk는 비동기 함수로, 오류 문구나 거짓이 아닌 값을 돌려준다
function fmDialog({ title, body, ok, danger, onOk, okDisabled }) {
  return new Promise((resolve) => {
    const error = el("p", { class: "form-error", hidden: true });
    const okBtn = el("button", { class: danger ? "btn fm-dangerfill" : "btn primary", type: "submit", text: ok || "확인" });
    okBtn.disabled = Boolean(okDisabled);
    const cancel = el("button", { class: "btn", type: "button", text: "취소" });
    const form = el("form", { method: "dialog", autocomplete: "off" }, el("h2", { text: title }), ...body.filter((x) => x != null), error,
      el("div", { class: "row end form-actions" }, cancel, okBtn));
    const dlg = el("dialog", { class: "fm-dlg" }, form);
    let done = false;
    cancel.addEventListener("click", () => dlg.close("cancel"));
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if (okBtn.disabled) return;
      okBtn.disabled = true;
      error.hidden = true;
      let res;
      try { res = onOk ? await onOk() : true; } catch (e) { res = e.message; }
      if (typeof res === "string") { error.textContent = res; error.hidden = false; okBtn.disabled = false; return; }
      if (res === false) { okBtn.disabled = false; return; }
      done = true;
      dlg.close("ok");
    });
    dlg.addEventListener("close", () => { dlg.remove(); resolve(done); });
    dlg.setOkEnabled = (on) => { okBtn.disabled = !on; };
    document.body.append(dlg);
    fmDialog.current = dlg;
    dlg.showModal();
    const input = form.querySelector("input:not([type=checkbox]):not([type=radio]), select");
    if (input) { input.focus(); if (input.select) input.select(); }
  });
}

async function fmPost(op, values) {
  return api("POST", `/api/files/${op}`, fileBody(op, values));
}

function fmRenameDialog(entry) {
  const dot = entry.type === "dir" ? -1 : entry.name.lastIndexOf(".");
  const ext = dot > 0 ? entry.name.slice(dot) : "";
  const input = el("input", { type: "text", spellcheck: "false", maxlength: "255", "aria-label": "새 이름" });
  input.value = dot > 0 ? entry.name.slice(0, dot) : entry.name;
  fmDialog({
    title: "이름 변경", ok: "바꾸기",
    body: [el("label", {}, "새 이름", el("span", { class: "fm-namebox" }, input, ext ? el("span", { class: "fm-ext", text: ext }) : null)),
      el("p", { class: "muted small", text: ext ? "확장자는 그대로 둡니다. 같은 이름이 있으면 바꾸지 않습니다." : "같은 이름이 있으면 바꾸지 않습니다." })],
    onOk: async () => {
      const name = input.value.trim() + ext;
      if (!input.value.trim()) return "이름을 적으십시오";
      if (name === entry.name) return true;
      try { await fmPost("rename", { root: fmRoot, path: entry.path, new_name: name }); } catch (e) { return e.message; }
      toast("이름을 바꿨습니다");
      fmSel.clear(); fmSel.add(entry.path.split("/").slice(0, -1).concat(name).join("/"));
      listFiles(true);
      return true;
    },
  });
}

function fmMoveDialog(items) {
  let destRoot = fmRoot;
  let destPath = fmPath;
  const moving = new Set(items.map((x) => x.path));
  const rootSel = el("select", { "aria-label": "허용 루트" }, ...fmInfo.roots.map((r) => el("option", { value: r.key, text: r.label })));
  rootSel.value = destRoot;
  const crumbs = el("nav", { class: "crumbs", "aria-label": "옮길 폴더 경로" });
  const list = el("div", { class: "fm-tree", role: "list" });
  const where = el("p", { class: "muted small" });
  let dlg = null;
  async function show() {
    const r = fmRootInfo(destRoot);
    const c = [el("button", { type: "button", text: r ? r.label : "/", onclick: () => { destPath = ""; show(); } })];
    let acc = "";
    for (const part of destPath ? destPath.split("/") : []) {
      acc = acc ? `${acc}/${part}` : part;
      const t = acc;
      c.push(el("span", { text: "/" }), el("button", { type: "button", text: part, onclick: () => { destPath = t; show(); } }));
    }
    crumbs.replaceChildren(...c);
    list.replaceChildren(el("p", { class: "muted small", text: "불러오는 중…" }));
    let data = null;
    try { data = await api("GET", `/api/files/list?${new URLSearchParams(fileBody("list", { root: destRoot, path: destPath }))}`); } catch (e) {
      list.replaceChildren(el("p", { class: "form-error", text: e.message }));
    }
    const same = destRoot === fmRoot && destPath === fmPath;
    if (data) {
      const dirs = data.entries.filter((x) => x.type === "dir");
      list.replaceChildren(...(dirs.length ? dirs.map((d) => {
        const self = destRoot === fmRoot && moving.has(d.path);
        const b = el("button", { type: "button", class: "fm-tree-item", text: `${d.name}/${self ? " (옮기는 폴더)" : ""}`, onclick: () => { destPath = d.path; show(); } });
        b.disabled = self;
        return b;
      }) : [el("p", { class: "muted small", text: "하위 폴더가 없습니다." })]));
    }
    where.textContent = same ? "지금 폴더입니다. 다른 폴더를 고르십시오." : `옮길 곳: ${r ? r.label : ""}/${destPath}`;
    if (dlg) dlg.setOkEnabled(Boolean(data) && !same);
  }
  rootSel.addEventListener("change", () => { destRoot = rootSel.value; destPath = ""; show(); });
  const p = fmDialog({
    title: "이동", ok: "여기로 옮기기", okDisabled: true,
    body: [el("p", { class: "fm-dfile", text: items.length === 1 ? items[0].name : `${items.length}개 항목` }),
      el("label", {}, "허용 루트", rootSel), crumbs, list, where],
    onOk: async () => {
      let res;
      try { res = await fmPost("move", { root: fmRoot, paths: items.map((x) => x.path), dest_root: destRoot, dest_path: destPath }); } catch (e) { return e.message; }
      toast(`${res.moved}개를 옮겼습니다`);
      fmSel.clear();
      listFiles();
      return true;
    },
  });
  dlg = fmDialog.current;
  show();
  return p;
}

function fmDeleteDialog(items) {
  const trash = fmInfo.delete_mode === "trash";
  const shown = items.slice(0, 20);
  const notes = FM_DELETE_NOTES.map((fn) => fmTry(fn, items)).filter(Boolean);
  const sure = trash ? null : el("input", { type: "checkbox" });
  const p = fmDialog({
    title: "삭제", ok: trash ? "휴지통으로" : "완전히 지우기", danger: true, okDisabled: !trash,
    body: [el("p", { text: trash ? "다음 항목을 휴지통(.trash)으로 옮깁니다." : "다음 항목을 완전히 지웁니다. 휴지통을 거치지 않아 되돌릴 수 없습니다." }),
      el("ul", { class: "fm-dellist" }, ...shown.map((x) => el("li", { text: x.name + (x.type === "dir" ? "/ (안의 것 모두)" : "") })),
        items.length > shown.length ? el("li", { class: "muted", text: `외 ${items.length - shown.length}개` }) : null),
      ...notes.map((t) => el("p", { class: "muted small", text: t })),
      sure ? el("label", { class: "check" }, sure, "되돌릴 수 없다는 것을 알고 지웁니다") : null],
    onOk: async () => {
      const mode = fmInfo.delete_mode; // 화면이 알려 준 방식을 그대로 서버에 보낸다
      let res;
      try { res = await fmPost("delete", { root: fmRoot, paths: items.map((x) => x.path), mode }); } catch (e) { return e.message; }
      toast(`${res.deleted}개를 ${trash ? "휴지통으로 옮겼습니다" : "지웠습니다"}`);
      fmSel.clear();
      listFiles();
      return true;
    },
  });
  if (sure) { const dlg = fmDialog.current; sure.addEventListener("change", () => dlg.setOkEnabled(sure.checked)); }
  return p;
}

function fmMkdirDialog() {
  const input = el("input", { type: "text", spellcheck: "false", maxlength: "255", "aria-label": "새 폴더 이름" });
  fmDialog({
    title: "새 폴더", ok: "만들기",
    body: [el("label", {}, "이름", input)],
    onOk: async () => {
      const name = input.value.trim();
      if (!name) return "이름을 적으십시오";
      try { await fmPost("mkdir", { root: fmRoot, path: fmPath, name }); } catch (e) { return e.message; }
      toast("폴더를 만들었습니다");
      listFiles(true);
      return true;
    },
  });
}

function bindFiles() {
  fmMenu = el("div", { id: "fm-menu", class: "fm-menu", role: "menu", hidden: true });
  fmSheetBg = el("div", { class: "fm-sheetbg", hidden: true, onclick: closeFileMenu });
  document.body.append(fmSheetBg, fmMenu);
  document.addEventListener("mousedown", (ev) => { if (!fmMenu.hidden && !fmMenu.contains(ev.target)) closeFileMenu(); }, true);
  document.addEventListener("keydown", (ev) => {
    if (fmMenu.hidden) return;
    if (ev.key === "Escape") { closeFileMenu(); return; }
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      const list = [...fmMenu.querySelectorAll("button:not(:disabled)")];
      const i = list.indexOf(document.activeElement);
      const next = list[(i + (ev.key === "ArrowDown" ? 1 : list.length - 1)) % list.length];
      if (next) next.focus();
    }
  });
  window.addEventListener("resize", closeFileMenu);
  window.addEventListener("scroll", (ev) => {
    if (fmPhone.matches || Date.now() - fmMenuOpenedAt < 500 || (ev.target instanceof Element && ev.target.closest("dialog, #fm-menu"))) return;
    closeFileMenu();
  }, true);
  $("fm-root").addEventListener("change", (e) => { fmRoot = e.target.value; fmPath = ""; fmSel.clear(); listFiles(); });
  $("fm-up").addEventListener("click", () => fmGo(fmPath.split("/").slice(0, -1).join("/")));
  $("fm-all").addEventListener("change", (e) => {
    fmSel.clear();
    if (e.target.checked) for (const x of fmEntries) fmSel.add(x.path);
    fmSyncSel();
  });
  $("fm-mkdir").addEventListener("click", () => { if (fmWritable()) fmMkdirDialog(); });
  // 표에 초점이 있을 때: Delete는 삭제 창, F2는 이름 변경, 메뉴 키·Shift+F10은 브라우저가 contextmenu를 낸다
  $("fm-tablewrap").addEventListener("keydown", (ev) => {
    if (ev.target.closest("input[type=text]")) return;
    const items = fmSelected();
    if (!items.length || !fmWritable() || items.some((x) => x.locked)) return;
    if (ev.key === "Delete") { ev.preventDefault(); fmDeleteDialog(items); }
    if (ev.key === "F2" && items.length === 1) { ev.preventDefault(); fmRenameDialog(items[0]); }
  });
}

// 확장이 파일 화면에 더하는 자리. 확장 스크립트는 이 파일 뒤에 불러온다(순서)
window.lrFiles = {
  registerAction: (spec) => FM_ACTIONS.push(spec),
  registerColumn: (spec) => FM_COLUMNS.push(spec),
  registerDecor: (fn) => FM_DECOR.push(fn),
  registerDeleteNote: (fn) => FM_DELETE_NOTES.push(fn),
  onListed: (fn) => FM_LISTED.push(fn),
  onView: (fn) => FM_VIEW.push(fn),
  refresh: () => (fmInfo ? listFiles(true) : loadFiles()),
  redecorate: () => { for (const row of fmRows.values()) fmDecorate(row); },
  dialog: fmDialog,
  selected: fmSelected,
  current: fmContext,
  isPhone: () => fmPhone.matches,
};

registerView("files", { load: loadFiles, bind: bindFiles, leave: () => { closeFileMenu(); return true; } });
