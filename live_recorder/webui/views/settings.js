"use strict";
// 설정 화면의 틀. 하위 탭 옮기기, 저장하지 않은 변경, 읽기와 저장, 화면의 날짜·시각 모양, 정보·로그 내려받기를 맡는다.
// 탭의 내용은 settings-hub.js(알림, 계정·보안, 파일 관리자)와 settings-platform.js(녹화, 플랫폼·확장)가 registerSettingsPart로 넣는다.
// 허브에 물린 플랫폼은 settings-hub.js를, 허브는 settings-platform.js를 불러오지 않는다.
// 틀은 두 파일의 함수를 부르지 않는다. 뼈대(app.js)의 공통 함수를 쓰고 registerView로 자기 화면을 등록한다.

let settingsLoaded = null;
let settingsReading = null;
let settingsSaving = false;

// ---- 설정 (하위 탭. 탭마다 그 탭의 설정 키만 저장한다) ----
// 하위 탭은 화면에 있는 것(중심부 넷과 켜진 확장이 넣은 것)을 순서대로 쓴다. 시작할 때 채운다
const SETTINGS_PARTS = [];
// 탭 이름 → 그 탭이 하는 일. 확장의 하위 탭도 같은 자리에 등록한다. 모두 없어도 된다.
//   form: 저장할 설정이 있는 폼. 없는 탭(정보)에는 저장하지 않은 변경이 생기지 않는다
//   values(f), fill(f, s): 화면 칸 → 설정 키와 그 반대. 한 폼을 여러 파일이 나눠 맡으면 addSettingsFields로 더한다
//   rows: 이름 있는 칸이 아닌 목록 { key, get, set, refresh }
//   ownApi: 저장을 스스로 한다. values는 변경 여부만 알리고, fill은 변경을 버릴 때 부른다
//   received(payload): 서버 값을 받아 칸을 채우기 전 / example(): 칸의 예시를 다시 보인다
//   confirmSave(changes, form): 저장 전에 물을 것 { value, field, host, text, label }. value가 바뀌면 다시 묻는다
//   extraDirty(), extraDiscard(): 폼 밖의 저장하지 않은 변경
//   bind(), open(), refresh(), load(): 시작할 때 / 설정에 들어와 읽기 전 / 설정을 읽은 뒤(끝나기를 기다린다) / 그다음
//   enter(): 탭을 골랐을 때 / hash(): #settings/ 뒤의 주소
//   fromHash(sub, { force }): 다른 탭에서 주소로 들어올 때 / hashChange(sub, trigger): 이 탭에 있는 채 주소가 바뀔 때(false면 되돌린다)
const SETTINGS_SPECS = {};
const SETTINGS_FIELDS = {}; // 탭 이름 → [{ values, fill }]

function registerSettingsPart(name, spec) {
  SETTINGS_SPECS[name] = { ...SETTINGS_SPECS[name], ...spec };
  if (spec.values) addSettingsFields(name, spec); // 확장의 fill은 this로 자기 rows를 읽는다
}

function addSettingsFields(name, fields) {
  (SETTINGS_FIELDS[name] ||= []).push(fields);
}

function settingsForm(part) {
  const id = SETTINGS_SPECS[part]?.form;
  return id ? $(id) : null;
}

let settingsPart = ""; // 시작할 때 첫 탭으로 정한다
// 탭마다 화면을 채울 때 쓴 값. 저장할 때는 사용자가 이 값에서 바꾼 칸만 보낸다(그 사이 서버에서 바뀐 다른 값을 덮지 않는다)
const partBase = {};
// 이름 있는 칸은 마지막으로 채운 화면 값과 비교한다. 처음에는 폼의 기본값을 쓴다.
const filledFields = {};
const initialRows = {};
const filledRows = {};

// 마지막으로 반영한 응답과 비교한다. 뒤에 시작한 읽기가 실패해도 앞의 응답을 쓸 수 있다.
const settingsReadOrder = {
  slots: new Map(),
  slot(name) {
    if (!this.slots.has(name)) this.slots.set(name, { started: 0, applied: 0 });
    return this.slots.get(name);
  },
  start(name) {
    const slot = this.slot(name);
    const id = ++slot.started;
    return () => {
      if (id <= slot.applied) return false;
      slot.applied = id;
      return true;
    };
  },
  invalidate(name) {
    const slot = this.slot(name);
    slot.applied = slot.started;
  },
};

function gib(bytes) {
  return +(bytes / 1024 ** 3).toFixed(2);
}

// 탭마다 화면 칸 → 설정 키. 화면에 없는 설정은 다루지 않는다
function partValues(part) {
  const f = settingsForm(part);
  return Object.assign({}, ...SETTINGS_FIELDS[part].map((fields) => fields.values(f)));
}

function fillPart(part, s) {
  const f = settingsForm(part);
  if (!f) return;
  partBase[part] = s;
  for (const fields of SETTINGS_FIELDS[part]) fields.fill(f, s);
  const { rows } = SETTINGS_SPECS[part];
  if (rows) filledRows[part] = rows.get();
  filledFields[part] = readPartFields(part);
}

// 고른 화면 모양으로 지금 시각을 보인다(저장하기 전에도 바로)
function showDisplayExample() {
  const f = $("settings-general-form");
  const shapes = { date: f.display_date_format.value, time: f.display_time_format.value };
  $("display-example").textContent = `${formatWhen(Date.now(), { shapes })} · 초를 더하면 ${formatWhen(Date.now(), { shapes, seconds: true })}`;
}

function readField(form, name) {
  const field = form.elements.namedItem(name);
  if (!field) return undefined;
  return field.type === "checkbox" ? field.checked : field.value;
}

function sameSetting(before, value) {
  return Array.isArray(value) ? JSON.stringify(before) === JSON.stringify(value) : before === value;
}

function readPartFields(part) {
  const form = settingsForm(part);
  const values = new Map();
  for (const { name } of form.elements) {
    if (name && !values.has(name)) values.set(name, readField(form, name));
  }
  return values;
}

function changedPartFields(part, base = filledFields[part]) {
  return new Map([...readPartFields(part)].filter(([name, value]) => value !== base.get(name)));
}

// 응답을 기다리는 동안 고친 칸은 화면 값을 남기고 비교 기준을 서버 값으로 바꾼다.
function fillKeepingEdits(part, s, mine = changedPartFields(part), rowBase) {
  const rows = editedRows(part, rowBase);
  const form = settingsForm(part);
  fillPart(part, s);
  let kept = false;
  for (const [name, value] of mine) {
    const field = form.elements.namedItem(name); // 채우면서 새로 만든 알림 사건 칸은 다시 찾는다
    if (!field || filledFields[part].get(name) === value) continue;
    if (field.type === "checkbox") field.checked = value; else field.value = value;
    kept = true;
  }
  const spec = SETTINGS_SPECS[part];
  if (rows !== undefined) spec.rows.set(rows);
  if (kept || rows !== undefined) refreshPartExamples(part);
}

function refreshPartExamples(part) {
  SETTINGS_SPECS[part]?.example?.();
  SETTINGS_SPECS[part]?.rows?.refresh?.();
}

function editedRows(part, before = filledRows[part] ?? initialRows[part]) {
  const value = SETTINGS_SPECS[part]?.rows?.get();
  return sameSetting(before, value) ? undefined : value;
}

function fillSettings(payload, savedPart, laterEdits, sentRows) {
  settingsLoaded = payload.settings;
  setDisplay({ date: payload.settings.display_date_format, time: payload.settings.display_time_format }); // 저장된 화면 모양
  for (const spec of Object.values(SETTINGS_SPECS)) spec.received?.(payload);
  for (const part of SETTINGS_PARTS) {
    if (!settingsForm(part) || SETTINGS_SPECS[part].ownApi) continue;
    if (part === savedPart) fillKeepingEdits(part, payload.settings, laterEdits, sentRows);
    else fillKeepingEdits(part, payload.settings);
  }
}

// 그 탭에서 사용자가 바꾼 값만 돌려준다
function collectSettings(part) {
  const changes = {};
  const base = partBase[part] || settingsLoaded;
  const rows = SETTINGS_SPECS[part]?.rows;
  for (const [key, value] of Object.entries(partValues(part))) {
    const before = key === rows?.key ? filledRows[part] : base[key];
    if (!sameSetting(before, value)) changes[key] = value;
  }
  return changes;
}

// 비밀 칸(텔레그램 봇, 비밀번호 변경)은 무엇이든 적혀 있으면 저장하지 않은 변경이다. 체크 상자는 기본값(접근 키 폐기는 켬)에서 바꿨을 때만 변경이다
function secretFormDirty(id) {
  return [...$(id).querySelectorAll("input")].some((i) => (i.type === "checkbox" ? i.checked !== i.defaultChecked : i.value));
}

function settingsFormDirty(part) {
  if (!settingsForm(part)) return false;
  if (SETTINGS_SPECS[part]?.ownApi) return Object.keys(partValues(part)).length > 0;
  return changedPartFields(part).size > 0 || editedRows(part) !== undefined;
}

function partDirty(part) {
  return settingsFormDirty(part) || Boolean(SETTINGS_SPECS[part]?.extraDirty?.());
}

function discardSettingsForm(part) {
  const form = settingsForm(part);
  if (!form) return;
  if (SETTINGS_SPECS[part].ownApi || settingsLoaded) {
    fillPart(part, settingsLoaded);
  } else {
    form.reset();
    SETTINGS_SPECS[part].rows?.set(initialRows[part]);
    refreshPartExamples(part);
  }
}

function discardPart(part) {
  discardSettingsForm(part);
  SETTINGS_SPECS[part]?.extraDiscard?.();
}

function confirmLeaveInnerPart(barId, discardFn, trigger) {
  const bar = $(barId);
  return inlineConfirm(bar, "저장하지 않은 변경이 있습니다. 버리고 옮길까요?", "버리고 옮기기", {
    danger: true,
    trigger: trigger || bar,
  }).then((ok) => {
    if (!ok) return false;
    discardFn();
    return true;
  });
}

// 저장하지 않은 변경이 있으면 확인을 받는다. 버리기로 하면 그 탭을 저장된 값으로 되돌린다
function confirmLeavePart(part, trigger) {
  if (!partDirty(part)) return true;
  return inlineConfirm($("settings-tabs"), "저장하지 않은 변경이 있습니다. 버리고 옮길까요?", "버리고 옮기기", {
    danger: true,
    trigger: trigger || $("settings-tabs"),
  }).then((ok) => {
    if (!ok) return false;
    discardPart(part);
    return true;
  });
}

function syncTabListAttrs(parts, active, tabPrefix, panelPrefix) {
  for (const name of parts) {
    const tab = $(`${tabPrefix}-${name}`);
    if (tab) {
      tab.setAttribute("aria-selected", String(name === active));
      tab.setAttribute("tabindex", name === active ? "0" : "-1");
    }
    const p = $(`${panelPrefix}-${name}`);
    if (p) p.hidden = name !== active;
  }
}

function bindInnerTabKeys(barId, getParts, getCurrent, selectFn, tabPrefix) {
  $(barId).addEventListener("keydown", (event) => {
    const parts = getParts();
    if (!parts.length) return;
    const i = Math.max(0, parts.indexOf(getCurrent()));
    const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: parts.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    const targetName = parts[(next + parts.length) % parts.length];
    selectFn(targetName, { focus: true, trigger: $(`${tabPrefix}-${targetName}`) });
  });
}

function makeSimpleSub({ outer, parts, tabPrefix, panelPrefix }) {
  let current = parts[0];
  const hash = () => (current === parts[0] ? outer : `${outer}/${current}`);
  const select = (part, opts) => {
    const { focus = false, push = true } = opts || {};
    if (!parts.includes(part)) part = parts[0];
    const changed = part !== current;
    if (changed) cancelInlineConfirm();
    current = part;
    syncTabListAttrs(parts, current, tabPrefix, panelPrefix);
    if (currentView === "settings" && settingsPart === outer && push && changed) {
      history.pushState(null, "", location.pathname + settingsHash());
    }
    if (focus && $(`${tabPrefix}-${current}`)) $(`${tabPrefix}-${current}`).focus();
    return true;
  };
  const apply = (sub, opts) => {
    const segs = String(sub || "").split("/").filter(Boolean);
    const raw = segs[0] || parts[0];
    const target = parts.includes(raw) ? raw : parts[0];
    const normalize = Boolean(segs.length && (!parts.includes(raw) || raw === parts[0] || segs.length > 1));
    select(target, { push: Boolean(opts && opts.push) });
    if (normalize && currentView === "settings" && settingsPart === outer) {
      history.replaceState(null, "", location.pathname + settingsHash());
    }
    return true;
  };
  const bind = (barId) => {
    for (const name of parts) {
      $(`${tabPrefix}-${name}`).addEventListener("click", (ev) => select(name, { trigger: ev.currentTarget }));
    }
    bindInnerTabKeys(barId, () => parts, () => current, select, tabPrefix);
  };
  return {
    bind, hash,
    enter: () => select(current, { push: false }),
    fromHash: (sub) => apply(sub, { push: false }),
    hashChange: (sub) => apply(sub, { push: false }),
  };
}

function parsePartPath(part) {
  const [top, ...rest] = String(part || "").split("/");
  return [top, rest.join("/")];
}

function settingsHash() {
  const spec = SETTINGS_SPECS[settingsPart];
  return `#settings/${spec?.hash ? spec.hash() : settingsPart}`;
}

let settingsNavSeq = 0;

async function selectSettingsPart(part, opts) {
  const { force = false, focus = false, trigger: optTrigger = null } = opts || {};
  const [top] = parsePartPath(part);
  const target = SETTINGS_PARTS.includes(top) ? top : SETTINGS_PARTS[0];
  const trigger = optTrigger || $(`stab-${target}`);
  if (!force && target !== settingsPart && partDirty(settingsPart) && hasInlineConfirmFor(trigger)) {
    activeInlineConfirm.okBtn.focus({ preventScroll: true });
    return false;
  }
  const mySeq = ++settingsNavSeq;
  if (!force && target !== settingsPart && partDirty(settingsPart)) {
    const ok = await confirmLeavePart(settingsPart, trigger);
    if (!ok || mySeq !== settingsNavSeq) {
      if (focus) $(`stab-${settingsPart}`).focus();
      return false;
    }
  }
  cancelInlineConfirm();
  settingsPart = target;
  for (const name of SETTINGS_PARTS) {
    const tab = $(`stab-${name}`);
    tab.setAttribute("aria-selected", String(name === target));
    tab.setAttribute("tabindex", name === target ? "0" : "-1");
    $(`spanel-${name}`).hidden = name !== target;
  }
  SETTINGS_SPECS[target]?.enter?.();
  if (currentView === "settings") history.replaceState(null, "", location.pathname + settingsHash());
  if (focus) $(`stab-${target}`).focus();
  return true;
}

function bindSettingsTabs() {
  SETTINGS_PARTS.push(...[...document.querySelectorAll("[data-stab]")].map((tab) => tab.dataset.stab));
  settingsPart = SETTINGS_PARTS[0];
  for (const spec of Object.values(SETTINGS_SPECS)) if (spec.bind) spec.bind();
  for (const name of SETTINGS_PARTS) {
    $(`stab-${name}`).addEventListener("click", (ev) => selectSettingsPart(name, { trigger: ev.currentTarget }));
  }
  // 좌우 화살표·Home·End로 탭을 옮긴다(WAI-ARIA 탭 패턴)
  $("settings-tabs").addEventListener("keydown", (event) => {
    const i = SETTINGS_PARTS.indexOf(settingsPart);
    const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: SETTINGS_PARTS.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    const targetName = SETTINGS_PARTS[(next + SETTINGS_PARTS.length) % SETTINGS_PARTS.length];
    selectSettingsPart(targetName, { focus: true, trigger: $(`stab-${targetName}`) });
  });
  for (const part of SETTINGS_PARTS) {
    const form = settingsForm(part);
    if (!form || SETTINGS_SPECS[part].ownApi) continue;
    const { rows } = SETTINGS_SPECS[part];
    if (rows) initialRows[part] = rows.get();
    filledFields[part] = readPartFields(part);
    form.addEventListener("submit", (event) => saveSettingsPart(event, part));
  }
  // 저장하지 않은 변경이 있는 채 창을 닫거나 새로고침하면 브라우저가 묻는다
  window.addEventListener("beforeunload", (event) => {
    if (currentView === "settings" && SETTINGS_PARTS.some(partDirty)) { event.preventDefault(); event.returnValue = ""; }
  });
}

async function saveSettingsPart(event, part) {
  event.preventDefault();
  const form = event.currentTarget;
  const trigger = event.submitter;
  if (settingsSaving) {
    toast("앞의 저장이 끝난 뒤 다시 저장하십시오", true);
    return;
  }
  if (!settingsLoaded) {
    settingsSaving = true;
    try {
      await (settingsReading || readSettings());
      if (!settingsLoaded) return;
    } finally {
      settingsSaving = false;
    }
  }

  let confirmed;
  while (!settingsSaving) {
    const changes = collectSettings(part);
    const sent = readPartFields(part);
    const sentRows = SETTINGS_SPECS[part]?.rows?.get();
    if (!Object.keys(changes).length) { toast("바뀐 값이 없습니다"); return; }

    // 물은 값이 바뀌면 확인을 다시 받는다. 확인 줄을 여는 동안 다른 칸도 고칠 수 있다.
    const ask = SETTINGS_SPECS[part].confirmSave?.(changes, form);
    if (ask && ask.value !== confirmed) {
      if (!(await inlineConfirm(ask.host, ask.text, ask.label, { trigger: trigger || ask.field }))) return;
      confirmed = ask.value;
      continue;
    }

    settingsSaving = true;
    try {
      const payload = await act(() => api("PATCH", "/api/settings", changes), "설정을 저장했습니다");
      if (payload) {
        settingsReadOrder.invalidate("settings");
        const laterEdits = changedPartFields(part, sent);
        fillSettings(payload, part, laterEdits, sentRows);
      }
    } finally {
      settingsSaving = false;
    }
    return;
  }
  toast("앞의 저장이 끝난 뒤 다시 저장하십시오", true);
}

async function readSettings() {
  const apply = settingsReadOrder.start("settings");
  const pending = (async () => {
    const payload = await act(() => api("GET", "/api/settings"));
    if (payload && apply()) fillSettings(payload);
  })();
  settingsReading = pending;
  try {
    await pending;
  } finally {
    if (settingsReading === pending) settingsReading = null;
  }
}

async function loadSettings() {
  const specs = Object.entries(SETTINGS_SPECS).filter(([name]) => SETTINGS_PARTS.includes(name)).map(([, spec]) => spec);
  for (const spec of specs) spec.open?.();
  await readSettings();
  await Promise.all(specs.map((spec) => spec.refresh?.()));
  for (const spec of specs) spec.load?.();
}

// ---- 화면의 날짜·시각 모양 ----
registerSettingsPart("general", {
  form: "settings-general-form",
  example: showDisplayExample,
  values: (f) => ({ display_date_format: f.display_date_format.value, display_time_format: f.display_time_format.value }),
  fill(f, s) {
    f.display_date_format.value = s.display_date_format;
    f.display_time_format.value = s.display_time_format;
    showDisplayExample();
  },
});

// ---- 정보 ----
// 이 서버를 돌리는 주요 요소의 판. 탭을 열 때마다 다시 읽는다(외부 도구는 돌고 있는 동안 갱신될 수 있다)
let aboutLoading = null;

function aboutGroup(title, rows) {
  return el("section", { class: "about-group" }, el("h3", { text: title }),
    el("dl", { class: "about-rows" }, ...rows.flatMap((r) => [el("dt", { text: r.label }), el("dd", { text: r.value })])));
}

function loadAbout() {
  if (aboutLoading) return aboutLoading;
  aboutLoading = (async () => {
    try {
      const info = await api("GET", "/api/about");
      const leftTitles = new Set(["프로그램", "실행 환경"]);
      const left = [];
      const right = [];
      for (const g of info.groups) (leftTitles.has(g.title) ? left : right).push(aboutGroup(g.title, g.rows));
      // 켜진 확장: 이름·판과 확장이 밝힌 줄
      const extRows = (info.extensions || []).flatMap((x) => [{ label: x.title, value: `판 ${x.version}` },
        ...x.rows.map((r) => ({ label: `${x.title} · ${r.label}`, value: r.value }))]);
      if (extRows.length) right.push(aboutGroup("켜진 확장", extRows));
      if (left.length && right.length) {
        $("about-list").replaceChildren(
          el("div", { class: "about-col" }, ...left),
          el("div", { class: "about-col" }, ...right),
        );
      } else {
        $("about-list").replaceChildren(...left, ...right);
      }
    } catch (e) {
      $("about-list").replaceChildren(el("p", { class: "about-error", text: `판 정보를 읽지 못했습니다: ${e.message}` }));
    } finally {
      aboutLoading = null;
    }
  })();
  return aboutLoading;
}

// ---- 로그 내려받기 ----
// "더 가리기"를 켤 때 한 번 묻는다. 취소하면 꺼진 채로 둔다. 끌 때는 묻지 않는다
const STRICT_EXPORT_CONFIRM = "더 가리기를 켜면 로그에서 채널·제목·파일 이름과 문장 같은 값이 빠져 문제 분석이 어려워집니다. 그래도 켤까요?";

async function confirmStrictExport() {
  const box = $("export-strict");
  if (!box.checked) {
    cancelInlineConfirmFor(box);
    return;
  }
  const ok = await inlineConfirm(box.closest(".export-row") || box.closest("label"), STRICT_EXPORT_CONFIRM, "켜기", {
    danger: true, trigger: box,
  });
  if (!ok) box.checked = false;
}

async function exportLogs(event) {
  event.preventDefault();
  const button = $("export-button");
  const result = $("export-result");
  button.disabled = true;
  result.textContent = "묶는 중…";
  try {
    const resp = await fetch(lrUrl("/api/logs/export"), {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify({ range: $("export-range").value, strict: $("export-strict").checked }),
    });
    if (resp.status === 401) { goLogin(); return; }
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      throw new Error(data.error || data.detail || `요청 실패 (${resp.status})`);
    }
    const blob = await resp.blob();
    const name = (/filename="([^"]+)"/.exec(resp.headers.get("Content-Disposition") || "") || [])[1] || document.title.replace(/\s+/g, "").toLowerCase() + "-logs.zip"; // 대체값: 표시 이름(문서 제목)에서 만든다
    const url = URL.createObjectURL(blob);
    const link = el("a", { href: url, download: name });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
    result.textContent = `${name} (${bytes(blob.size)})`;
  } catch (e) {
    result.textContent = "";
    toast(e.message, true);
  } finally {
    button.disabled = false;
  }
}

const aboutSub = makeSimpleSub({ outer: "about", parts: ["main", "export"], tabPrefix: "abstab", panelPrefix: "abspanel" });

registerSettingsPart("about", $("export-form") ? {
  ...aboutSub,
  bind() {
    aboutSub.bind("about-subtabs");
    $("export-form").addEventListener("submit", exportLogs);
    $("export-strict").addEventListener("change", confirmStrictExport);
  },
  enter() {
    aboutSub.enter();
    loadAbout();
  },
} : { enter() { loadAbout(); } }); // 로그 내려받기가 없는 화면(허브)

function bindSettings() {
  bindSettingsTabs();
  const gf = $("settings-general-form");
  for (const name of ["display_date_format", "display_time_format"]) gf[name].addEventListener("change", showDisplayExample);
}

registerView("settings", {
  load: loadSettings,
  bind: bindSettings,
  // 저장하지 않은 변경이 있으면 다른 메뉴로 가기 전에 확인을 받는다
  leave: (_nextView, trigger) => confirmLeavePart(settingsPart, trigger),
  enter(again) {
    selectSettingsPart(settingsPart, { force: true });
    return !(again && SETTINGS_PARTS.some(partDirty)); // 고치던 값을 다시 읽어 덮지 않는다
  },
  hash: () => settingsHash(),
  fromHash(part, viaHashChange) {
    const [top, sub] = parsePartPath(part);
    if (SETTINGS_PARTS.includes(top) && !(viaHashChange && top !== settingsPart && partDirty(settingsPart))) {
      settingsPart = top;
      SETTINGS_SPECS[top]?.fromHash?.(sub, { force: !viaHashChange });
    }
  },
  async hashChange(part) {
    const [top, sub] = parsePartPath(part);
    if (top === settingsPart) {
      const spec = SETTINGS_SPECS[top];
      const ok = spec?.hashChange ? await spec.hashChange(sub, `hash:settings/${part}`) : await selectSettingsPart(top);
      if (ok === false) history.replaceState(null, "", location.pathname + settingsHash());
      return;
    }
    if (SETTINGS_PARTS.includes(top) && partDirty(settingsPart)) {
      history.replaceState(null, "", location.pathname + settingsHash());
      const ok = await confirmLeavePart(settingsPart, `hash:settings/${part}`);
      if (!ok) return;
    }
    await SETTINGS_SPECS[top]?.fromHash?.(sub, { force: true });
    if (!(await selectSettingsPart(top, { force: true }))) history.replaceState(null, "", location.pathname + settingsHash());
  },
});
