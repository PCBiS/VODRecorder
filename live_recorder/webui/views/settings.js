"use strict";
// 설정 화면. 하위 탭, 파일 이름 토큰, 시간대 규칙, 정보·로그 내려받기, 확장 켜고 끄기. 뼈대(app.js)의 공통 함수를 쓰고 registerView로 자기 화면을 등록한다.

let settingsLoaded = null;

// ---- 설정 ----
// ---- 설정 (하위 탭. 탭마다 그 탭의 설정 키만 저장한다) ----
// 하위 탭은 화면에 있는 것(중심부 넷과 켜진 확장이 넣은 것)을 순서대로 쓴다. 시작할 때 채운다
const SETTINGS_PARTS = [];
// 저장할 설정이 없는 탭(정보)은 여기에 없다. 그런 탭은 저장하지 않은 변경이 생기지 않는다
const PART_FORMS = { record: "settings-form", notify: "settings-notify-form",
  account: "settings-account-form", general: "settings-general-form" };
// 확장이 넣은 하위 탭(예: downloads의 "다시보기"): { form, values(f), fill(f, s), load(), bind() }
const SETTINGS_EXT_PARTS = {};

function registerSettingsPart(name, spec) {
  SETTINGS_EXT_PARTS[name] = spec;
  PART_FORMS[name] = spec.form;
}
let settingsEvents = [];
let patternProblem = null; // 저장된 패턴을 쓸 수 없어 기본 패턴을 쓰는 중이면 {stored, reason}
let settingsPart = "record";
// 탭마다 화면을 채울 때 쓴 값. 저장할 때는 사용자가 이 값에서 바꾼 칸만 보낸다(그 사이 서버에서 바뀐 다른 값을 덮지 않는다)
const partBase = {};

function gib(bytes) {
  return +(bytes / 1024 ** 3).toFixed(2);
}

// 탭마다 화면 칸 → 설정 키. 화면에 없는 설정은 다루지 않는다
function partValues(part) {
  const f = $(PART_FORMS[part]);
  if (SETTINGS_EXT_PARTS[part]) return SETTINGS_EXT_PARTS[part].values(f);
  if (part === "record") {
    return {
      min_free_bytes: Math.round(Number(f.min_free_gib.value) * 1024 ** 3),
      timemachine_enabled: f.timemachine_enabled.checked,
      rewind_seconds: Number(f.rewind_seconds.value),
      remux_enabled: f.remux_enabled.checked,
      delete_original: f.delete_original.checked,
      merge_auto: f.merge_auto.checked,
      merge_pause_mode: f.merge_pause_mode.value,
      merge_fragment_auto_delete: f.merge_fragment_auto_delete.checked,
      merge_fragment_delete_days: Number(f.merge_fragment_delete_days.value),
      filename_pattern: f.filename_pattern.value,
      filename_date_format: f.filename_date_format.value,
      filename_time_format: f.filename_time_format.value,
    };
  }
  if (part === "notify") {
    const out = { notify_enabled: f.notify_enabled.checked, notify_dedupe_seconds: Number(f.notify_dedupe_seconds.value) };
    for (const box of $("event-list").querySelectorAll("input[type=checkbox]")) out[box.name] = box.checked;
    return out;
  }
  if (part === "account") {
    return {
      session_minutes: Number(f.session_minutes.value),
      login_limit_enabled: f.login_limit_enabled.checked,
      trusted_proxies: lines(f.trusted_proxies.value),
    };
  }
  return {
    display_date_format: f.display_date_format.value,
    display_time_format: f.display_time_format.value,
    fm_enabled: f.fm_enabled.checked,
    fm_readonly: f.fm_readonly.checked,
    fm_trash: f.fm_trash.checked,
    fm_show_hidden: f.fm_show_hidden.checked,
    dotdir_quarantine_enabled: f.dotdir_quarantine_enabled.checked,
    fm_zip_max_gib: Number(f.fm_zip_max_gib.value),
    fm_roots: lines(f.fm_roots.value),
  };
}

function fillPart(part, s) {
  if (!PART_FORMS[part]) return;
  partBase[part] = s;
  const f = $(PART_FORMS[part]);
  if (SETTINGS_EXT_PARTS[part]) {
    SETTINGS_EXT_PARTS[part].fill(f, s);
  } else if (part === "record") {
    f.min_free_gib.value = gib(s.min_free_bytes);
    f.timemachine_enabled.checked = s.timemachine_enabled;
    f.rewind_seconds.value = s.rewind_seconds;
    f.remux_enabled.checked = s.remux_enabled;
    f.delete_original.checked = s.delete_original;
    f.merge_auto.checked = Boolean(s.merge_auto);
    f.merge_pause_mode.value = s.merge_pause_mode || "global";
    f.merge_fragment_auto_delete.checked = Boolean(s.merge_fragment_auto_delete);
    f.merge_fragment_delete_days.value = s.merge_fragment_delete_days ?? 30;
    // 저장된 패턴을 쓸 수 없으면 칸에는 저장된 값을 보이고 기본 패턴을 쓰고 있다고 알린다
    f.filename_pattern.value = patternProblem ? patternProblem.stored : s.filename_pattern;
    if (patternProblem) partBase[part] = { ...s, filename_pattern: patternProblem.stored };
    const note = $("filename-pattern-problem");
    note.hidden = !patternProblem;
    note.textContent = patternProblem ? `모르는 토큰이 있어 기본 패턴을 쓰고 있습니다(${patternProblem.reason}). 기본 패턴: ${s.filename_pattern}` : "";
    f.filename_date_format.value = s.filename_date_format;
    f.filename_time_format.value = s.filename_time_format;
    showFilenameExample();
  } else if (part === "notify") {
    f.notify_enabled.checked = s.notify_enabled;
    f.notify_dedupe_seconds.value = s.notify_dedupe_seconds;
    $("event-list").replaceChildren(...settingsEvents.map((ev) => {
      const box = el("input", { type: "checkbox", name: ev.key });
      box.checked = Boolean(s[ev.key]);
      return el("label", { class: "check" }, box, ev.label, ev.required ? el("span", { class: "req", text: "필수" }) : null);
    }));
  } else if (part === "account") {
    f.session_minutes.value = s.session_minutes;
    f.login_limit_enabled.checked = s.login_limit_enabled;
    f.trusted_proxies.value = s.trusted_proxies.join("\n");
  } else {
    f.display_date_format.value = s.display_date_format;
    f.display_time_format.value = s.display_time_format;
    showDisplayExample();
    for (const key of ["fm_enabled", "fm_readonly", "fm_trash", "fm_show_hidden"]) f[key].checked = s[key];
    f.dotdir_quarantine_enabled.checked = s.dotdir_quarantine_enabled !== false;
    f.fm_zip_max_gib.value = s.fm_zip_max_gib ?? 100;
    f.fm_roots.value = s.fm_roots.join("\n");
  }
}

// 고른 모양과 지금의 패턴으로 서버가 실제 규칙대로 만든 예시 이름
let filenameExampleTimer = null;
function showFilenameExample() {
  showTokenTable();
  clearTimeout(filenameExampleTimer);
  filenameExampleTimer = setTimeout(async () => {
    const f = $("settings-form");
    const q = new URLSearchParams({ pattern: f.filename_pattern.value, date_format: f.filename_date_format.value,
      time_format: f.filename_time_format.value });
    const box = $("filename-example");
    try {
      const res = await api("GET", `/api/settings/filename-example?${q}`);
      box.textContent = res.example;
      box.classList.remove("bad-text");
    } catch (e) {
      box.textContent = e.message;
      box.classList.add("bad-text");
    }
  }, 250);
}

// 토큰 설명 표. 토큰 목록과 예시 값은 서버(naming.TOKEN_HELP)에서 받는다. 날짜·시각 모양을 바꾸면 다시 받는다
let tokenShapes = "";
async function showTokenTable() {
  const f = $("settings-form");
  const key = `${f.filename_date_format.value}|${f.filename_time_format.value}`;
  if (key === tokenShapes) return;
  tokenShapes = key;
  const q = new URLSearchParams({ date_format: f.filename_date_format.value, time_format: f.filename_time_format.value });
  const data = await act(() => api("GET", `/api/settings/filename-tokens?${q}`));
  if (!data) { tokenShapes = ""; return; }
  $("token-rows").replaceChildren(...data.tokens.map((t) => el("div", { class: "token-row", role: "row" },
    el("span", { role: "cell" }, el("button", { class: "token-insert", type: "button", text: `{${t.token}}`,
      "aria-label": `{${t.token}} 넣기`, onclick: () => insertToken(t.token) })),
    el("span", { role: "cell", text: t.meaning }),
    el("span", { role: "cell" }, el("code", { text: t.example })))));
}

// 패턴 칸의 커서 자리에 토큰을 넣는다. 저장하지 않은 변경이 된다
function insertToken(name) {
  const input = $("settings-form").filename_pattern;
  const start = input.selectionStart ?? input.value.length;
  const end = input.selectionEnd ?? input.value.length;
  input.setRangeText(`{${name}}`, start, end, "end");
  input.focus();
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

// 고른 화면 모양으로 지금 시각을 보인다(저장하기 전에도 바로)
function showDisplayExample() {
  const f = $("settings-general-form");
  const shapes = { date: f.display_date_format.value, time: f.display_time_format.value };
  $("display-example").textContent = `${formatWhen(Date.now(), { shapes })} · 초를 더하면 ${formatWhen(Date.now(), { shapes, seconds: true })}`;
}

// only를 주면 그 탭과 고치던 것이 없는 탭만 새 값으로 채운다(다른 탭에서 고치던 칸은 그대로 둔다)
function fillSettings(payload, only) {
  const keep = only ? SETTINGS_PARTS.filter((part) => part !== only && partDirty(part)) : [];
  settingsLoaded = payload.settings;
  settingsEvents = payload.events;
  patternProblem = payload.filename_pattern_problem || null;
  setDisplay({ date: payload.settings.display_date_format, time: payload.settings.display_time_format }); // 저장된 화면 모양
  for (const part of SETTINGS_PARTS) if (!keep.includes(part)) fillPart(part, payload.settings);
  setBadge($("tg-token"), payload.telegram.bot_token, "설정됨", "없음");
  setBadge($("tg-chat"), payload.telegram.chat_id, "설정됨", "없음");
}

// 그 탭에서 사용자가 바꾼 값만 돌려준다
function collectSettings(part) {
  const changes = {};
  const base = partBase[part] || settingsLoaded;
  for (const [key, value] of Object.entries(partValues(part))) {
    const before = base[key];
    const same = Array.isArray(value) ? JSON.stringify(before) === JSON.stringify(value) : before === value;
    if (!same) changes[key] = value;
  }
  return changes;
}

// 비밀 칸(텔레그램 봇, 비밀번호 변경)은 무엇이든 적혀 있으면 저장하지 않은 변경이다. 체크 상자는 기본값(접근 키 폐기는 켬)에서 바꿨을 때만 변경이다
const PART_SECRET_FORMS = { notify: "telegram-form", account: "password-form" };

function mainPartDirty() {
  return Boolean(settingsLoaded && PART_FORMS.general && Object.keys(collectSettings("general")).length);
}

function partDirty(part) {
  if (part === "general") return mainPartDirty() || extDirty();
  if (!settingsLoaded || !PART_FORMS[part]) return false;
  if (Object.keys(collectSettings(part)).length) return true;
  const secret = PART_SECRET_FORMS[part];
  return Boolean(secret && [...$(secret).querySelectorAll("input")].some((i) => (i.type === "checkbox" ? i.checked !== i.defaultChecked : i.value)));
}

function discardPart(part) {
  if (settingsLoaded) fillPart(part, settingsLoaded); // 버리면 가장 최근에 받은 값으로 채운다
  if (PART_SECRET_FORMS[part]) $(PART_SECRET_FORMS[part]).reset();
  if (part === "general") {
    syncExtDraft(true);
    if (generalPart !== "main") renderGeneralPanels();
  }
}

function isExtSubtab(part) {
  return part === "common" || usablePlatforms().some((p) => p.id === part);
}

function generalSubDirty(part, nextPart) {
  if (part === "main") return mainPartDirty();
  if (isExtSubtab(part) && !isExtSubtab(nextPart)) return extDirty();
  return false;
}

function discardGeneralSub(part) {
  if (part === "main" && settingsLoaded) fillPart("general", settingsLoaded);
  if (isExtSubtab(part)) {
    syncExtDraft(true);
    renderGeneralPanels();
  }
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

function confirmLeaveGeneralPart(part, trigger) {
  return confirmLeaveInnerPart("general-subtabs", () => discardGeneralSub(part), trigger);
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
  const hash = () => (current === parts[0] ? `#settings/${outer}` : `#settings/${outer}/${current}`);
  const select = (part, opts) => {
    const { focus = false, push = true } = opts || {};
    if (!parts.includes(part)) part = parts[0];
    const changed = part !== current;
    if (changed) cancelInlineConfirm();
    current = part;
    syncTabListAttrs(parts, current, tabPrefix, panelPrefix);
    if (currentView === "settings" && settingsPart === outer && push && changed) {
      history.pushState(null, "", location.pathname + hash());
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
      history.replaceState(null, "", location.pathname + hash());
    }
    return true;
  };
  return { parts, tabPrefix, get: () => current, hash, select, apply };
}

const recordSub = makeSimpleSub({ outer: "record", parts: ["main", "merge", "name"], tabPrefix: "rstab", panelPrefix: "rspanel" });
const aboutSub = makeSimpleSub({ outer: "about", parts: ["main", "export"], tabPrefix: "abstab", panelPrefix: "abspanel" });

const ACCOUNT_PARTS = ["main", "password", "keys"];
let accountPart = "main";
let apiKeysEnabled = null;
let accountNavSeq = 0;

function allowedAccountParts() {
  return apiKeysEnabled === false ? ["main", "password"] : ACCOUNT_PARTS;
}

function visibleAccountParts() {
  return apiKeysEnabled === true ? ACCOUNT_PARTS : ["main", "password"];
}

function accountHash() {
  return accountPart === "main" ? "#settings/account" : `#settings/account/${accountPart}`;
}

function mainAccountDirty() {
  return Boolean(settingsLoaded && PART_FORMS.account && Object.keys(collectSettings("account")).length);
}

function passwordFormDirty() {
  const form = $("password-form");
  return Boolean(form && [...form.querySelectorAll("input")].some((i) => (i.type === "checkbox" ? i.checked !== i.defaultChecked : i.value)));
}

function accountSubDirty(part, nextPart) {
  if (part === nextPart) return false;
  if (part === "main") return mainAccountDirty();
  if (part === "password") return passwordFormDirty();
  return false;
}

function discardAccountSub(part) {
  if (part === "main" && settingsLoaded) fillPart("account", settingsLoaded);
  if (part === "password") $("password-form").reset();
}

async function selectAccountPart(part, opts) {
  const { focus = false, push = true, force = false, trigger: optTrigger = null } = opts || {};
  const allowed = allowedAccountParts();
  if (!allowed.includes(part)) part = "main";
  const trigger = optTrigger || $(`astab-${part}`);
  if (!force && part !== accountPart && accountSubDirty(accountPart, part)) {
    if (hasInlineConfirmFor(trigger)) {
      activeInlineConfirm.okBtn.focus({ preventScroll: true });
      return false;
    }
    const mySeq = ++accountNavSeq;
    const ok = await confirmLeaveInnerPart("account-subtabs", () => discardAccountSub(accountPart), trigger);
    if (!ok || mySeq !== accountNavSeq) {
      if (focus && $(`astab-${accountPart}`)) $(`astab-${accountPart}`).focus();
      return false;
    }
  }
  const changed = part !== accountPart;
  if (changed) cancelInlineConfirm();
  accountPart = part;
  syncTabListAttrs(ACCOUNT_PARTS, accountPart, "astab", "akpanel");
  if (currentView === "settings" && settingsPart === "account" && push && changed) {
    history.pushState(null, "", location.pathname + accountHash());
  }
  if (focus && $(`astab-${accountPart}`)) $(`astab-${accountPart}`).focus();
  return true;
}

async function applyAccountSub(sub, opts) {
  const { push = false, force = false, trigger = null } = opts || {};
  const segs = String(sub || "").split("/").filter(Boolean);
  const raw = segs[0] || "main";
  const allowed = allowedAccountParts();
  const target = allowed.includes(raw) ? raw : "main";
  const normalize = Boolean(segs.length && (!allowed.includes(raw) || raw === "main" || segs.length > 1));
  const ok = await selectAccountPart(target, { push, force, trigger });
  if (ok && normalize && currentView === "settings" && settingsPart === "account") {
    history.replaceState(null, "", location.pathname + accountHash());
  }
  return ok;
}

const STATIC_GENERAL_PARTS = ["main", "platform", "common"];
let generalPart = "main";
let disabledTabNotice = "";
let toolsLoaded = [];
let generalNavSeq = 0;

function parsePartPath(part) {
  const [top, ...rest] = String(part || "").split("/");
  return [top, rest.join("/")];
}

function generalParts() {
  return [...STATIC_GENERAL_PARTS, ...usablePlatforms().map((p) => p.id)];
}

function generalHash() {
  if (generalPart === "main") return "#settings/general";
  return `#settings/general/${encodeURIComponent(generalPart)}`;
}

async function applyGeneralSub(sub, opts) {
  const { push = false, force = false, trigger = null } = opts || {};
  const segs = String(sub || "").split("/").filter(Boolean);
  let target = "main";
  let nextNotice = "";
  let normalize = false;

  if (!segs.length || segs[0] === "main") {
    target = "main";
  } else if (segs[0] === "ext") {
    target = "common";
    normalize = true;
  } else if (segs[0] === "common") {
    target = "common";
  } else if (segs[0] === "platform" && !segs[1]) {
    target = "platform";
  } else {
    const pid = segs[0] === "platform" ? segs[1] : segs[0];
    if (segs[0] === "platform") normalize = true;
    if (pid === "common") {
      target = "common";
      normalize = true;
    } else {
      const plat = platforms.find((p) => p.id === pid);
      if (plat && plat.enabled !== false) {
        target = plat.id;
      } else if (plat) {
        target = "platform";
        nextNotice = `${plat.name} 플랫폼이 꺼져 있습니다. 먼저 켜야 합니다.`;
        normalize = true;
      } else {
        target = segs[0] === "platform" ? "platform" : "main";
        normalize = true;
      }
    }
  }

  const ok = await selectGeneralPart(target, { push, force, trigger, notice: nextNotice });
  if (ok && normalize && currentView === "settings" && settingsPart === "general") {
    history.replaceState(null, "", location.pathname + generalHash());
  }
  return ok;
}

function syncGeneralTabAttrs() {
  const parts = generalParts();
  const active = parts.includes(generalPart) ? generalPart : "main";
  for (const name of parts) {
    const tab = $(`gstab-${name}`);
    if (tab) {
      tab.setAttribute("aria-selected", String(name === active));
      tab.setAttribute("tabindex", name === active ? "0" : "-1");
    }
    const p = $(`gspanel-${name}`);
    if (p) {
      p.hidden = name !== active;
      if (name === active && isExtSubtab(name)) {
        for (const box of p.querySelectorAll(".extensions-list input")) box.checked = Boolean(extDraft[box.name]);
      }
    }
  }
}

function applyGeneralPartDom(part, opts) {
  const { focus = false, push = true, notice = "" } = opts || {};
  const changed = part !== generalPart;
  generalPart = part;
  const noticeChanged = notice !== disabledTabNotice;
  disabledTabNotice = notice;
  if (part === "platform" && noticeChanged) renderPlatformList();
  syncGeneralTabAttrs();
  if (currentView === "settings" && settingsPart === "general" && push && changed) {
    history.pushState(null, "", location.pathname + generalHash());
  }
  if (focus && $(`gstab-${part}`)) $(`gstab-${part}`).focus();
}

async function selectGeneralPart(part, opts) {
  const { focus = false, push = true, force = false, trigger: optTrigger = null, notice = "" } = opts || {};
  const parts = generalParts();
  if (!parts.includes(part)) part = "main";
  const trigger = optTrigger || $(`gstab-${part}`);
  if (!force && part !== generalPart && generalSubDirty(generalPart, part)) {
    if (hasInlineConfirmFor(trigger)) {
      activeInlineConfirm.okBtn.focus({ preventScroll: true });
      return false;
    }
    const mySeq = ++generalNavSeq;
    const ok = await confirmLeaveGeneralPart(generalPart, trigger);
    if (!ok || mySeq !== generalNavSeq) {
      if (focus && $(`gstab-${generalPart}`)) $(`gstab-${generalPart}`).focus();
      return false;
    }
  }
  if (part !== generalPart) cancelInlineConfirm();
  applyGeneralPartDom(part, { focus, push, notice });
  return true;
}

function settingsHash() {
  const ext = SETTINGS_EXT_PARTS[settingsPart];
  if (ext && ext.hash) return `#settings/${ext.hash()}`;
  if (settingsPart === "record") return recordSub.hash();
  if (settingsPart === "account") return accountHash();
  if (settingsPart === "general") return generalHash();
  if (settingsPart === "about") return aboutSub.hash();
  return `#settings/${settingsPart}`;
}

let settingsNavSeq = 0;

async function selectSettingsPart(part, opts) {
  const { force = false, focus = false, trigger: optTrigger = null } = opts || {};
  const [top] = parsePartPath(part);
  const target = SETTINGS_PARTS.includes(top) ? top : "record";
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
  if (target === "record") recordSub.select(recordSub.get(), { push: false });
  if (target === "account") {
    selectAccountPart(accountPart, { push: false, force: true });
    if (apiKeysEnabled !== null) loadApiKeys();
  }
  if (target === "general") selectGeneralPart(generalPart, { push: false });
  if (target === "about") {
    aboutSub.select(aboutSub.get(), { push: false });
    loadAbout();
  }
  if (currentView === "settings") history.replaceState(null, "", location.pathname + settingsHash());
  if (focus) $(`stab-${target}`).focus();
  return true;
}

function bindSettingsTabs() {
  SETTINGS_PARTS.push(...[...document.querySelectorAll("[data-stab]")].map((tab) => tab.dataset.stab));
  for (const spec of Object.values(SETTINGS_EXT_PARTS)) if (spec.bind) spec.bind();
  for (const name of SETTINGS_PARTS) {
    $(`stab-${name}`).addEventListener("click", (ev) => selectSettingsPart(name, { trigger: ev.currentTarget }));
  }
  const rf = $("settings-form");
  for (const name of ["filename_pattern", "filename_date_format", "filename_time_format"]) {
    rf[name].addEventListener(name === "filename_pattern" ? "input" : "change", showFilenameExample);
  }
  const gf = $("settings-general-form");
  for (const name of ["display_date_format", "display_time_format"]) gf[name].addEventListener("change", showDisplayExample);
  // 좌우 화살표·Home·End로 탭을 옮긴다(WAI-ARIA 탭 패턴)
  $("settings-tabs").addEventListener("keydown", (event) => {
    const i = SETTINGS_PARTS.indexOf(settingsPart);
    const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: SETTINGS_PARTS.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    const targetName = SETTINGS_PARTS[(next + SETTINGS_PARTS.length) % SETTINGS_PARTS.length];
    selectSettingsPart(targetName, { focus: true, trigger: $(`stab-${targetName}`) });
  });
  for (const [barId, sub] of [["record-subtabs", recordSub], ["about-subtabs", aboutSub]]) {
    for (const name of sub.parts) {
      $(`${sub.tabPrefix}-${name}`).addEventListener("click", (ev) => sub.select(name, { trigger: ev.currentTarget }));
    }
    bindInnerTabKeys(barId, () => sub.parts, sub.get, sub.select, sub.tabPrefix);
  }
  for (const name of ACCOUNT_PARTS) {
    $(`astab-${name}`).addEventListener("click", (ev) => selectAccountPart(name, { trigger: ev.currentTarget }));
  }
  bindInnerTabKeys("account-subtabs", visibleAccountParts, () => accountPart, selectAccountPart, "astab");
  for (const name of STATIC_GENERAL_PARTS) {
    $(`gstab-${name}`).addEventListener("click", (ev) => selectGeneralPart(name, { trigger: ev.currentTarget }));
  }
  bindInnerTabKeys("general-subtabs", generalParts, () => generalPart, selectGeneralPart, "gstab");
  for (const part of SETTINGS_PARTS) {
    if (!PART_FORMS[part]) continue;
    $(PART_FORMS[part]).addEventListener("submit", async (event) => {
      event.preventDefault();
      const changes = collectSettings(part);
      if (!Object.keys(changes).length) { toast("바뀐 값이 없습니다"); return; }
      // 조각 보관 기간이 10년(3650일)을 넘으면 오타일 수 있어 한 번 묻는다. 0은 무제한, 서버 상한은 36500일
      const keepDays = Number(changes.merge_fragment_delete_days);
      if (keepDays > 3650) {
        const field = event.target.elements.merge_fragment_delete_days;
        const ok = await inlineConfirm(field.closest("label") || field,
          `조각 보관 기간을 ${keepDays}일(약 ${Math.round(keepDays / 365)}년)로 저장할까요? 10년이 넘습니다. 오래 남기려면 0(무제한 보관)을 쓸 수 있습니다.`,
          "이대로 저장", { trigger: event.submitter || field });
        if (!ok) return;
      }
      const payload = await act(() => api("PATCH", "/api/settings", changes), "설정을 저장했습니다");
      if (payload) fillSettings(payload, part);
    });
  }
  // 저장하지 않은 변경이 있는 채 창을 닫거나 새로고침하면 브라우저가 묻는다
  window.addEventListener("beforeunload", (event) => {
    if (currentView === "settings" && SETTINGS_PARTS.some(partDirty)) { event.preventDefault(); event.returnValue = ""; }
  });
}

async function loadSettings() {
  const payload = await act(() => api("GET", "/api/settings"));
  if (payload) fillSettings(payload);
  await refreshPlatformsAndTools();
  loadApiKeys();
  for (const name of SETTINGS_PARTS) if (SETTINGS_EXT_PARTS[name] && SETTINGS_EXT_PARTS[name].load) SETTINGS_EXT_PARTS[name].load();
}

// ---- 접근 키 ----
const APIKEY_CONFIRM = {
  view: "이 키를 가진 프로그램은 화면 없이 채널 상태·기록·다운로드 작업·파일 목록을 읽고 녹화 파일을 내려받을 수 있습니다. 발급할까요?",
  operate: "이 키를 가진 프로그램은 화면 없이 녹화를 시작·중지하고 채널을 더하거나 지울 수 있습니다. 다운로드 작업도 더하고 취소할 수 있습니다. 발급할까요?",
};

async function loadApiKeys() {
  const info = await api("GET", "/api/keys").catch(() => null);
  const enabled = Boolean(info && info.enabled);
  apiKeysEnabled = enabled;
  const group = $("apikeys-group");
  group.hidden = !enabled;
  const keysTab = $("astab-keys");
  if (keysTab) keysTab.hidden = !enabled;
  if (!enabled) {
    if (accountPart === "keys") {
      await applyAccountSub("main", { push: false, force: true });
      if (currentView === "settings" && settingsPart === "account") {
        history.replaceState(null, "", location.pathname + settingsHash());
      }
    }
    return;
  }
  const when = (v) => (v ? formatWhen(v) : "");
  $("apikeys-table").tBodies[0].replaceChildren(...info.keys.map((k) => {
    const tr = el("tr", {},
      el("td", { text: k.name }), el("td", { text: k.scope_label + (k.chat_read ? " · 채팅 읽기" : "") }), el("td", {}, el("code", { text: k.prefix })),
      el("td", { text: when(k.created_at) }), el("td", { text: k.expires_at ? when(k.expires_at) + (k.expired ? " (만료됨)" : "") : "없음" }),
      el("td", { text: k.last_used_at ? `${when(k.last_used_at)} (${k.uses}번)` : "쓴 적 없음" }));
    const revBtn = el("button", { class: "btn danger", type: "button", text: "폐기", onclick: () => revokeApiKey(k, revBtn, tr) });
    const actions = el("td", {}, revBtn);
    // 채팅 확장이 켜져 있으면 확장이 발급 폼 안에 #chat-key를 끼워 넣는다(기본 화면에는 없다)
    if (!k.expired && ($("apikeys-form").querySelector("#chat-key") || k.chat_read)) {
      const label = k.chat_read ? "채팅 읽기 회수" : "채팅 읽기 허용";
      const toggle = el("button", { class: "btn", type: "button", text: label, onclick: async () => {
        const note = k.chat_read ? "이 키의 채팅 조회가 즉시 차단됩니다." : "이 키를 가진 프로그램이 채팅 본문과 닉네임을 읽고 사용자 식별값과 후원 정보가 포함된 보관용 사본을 받을 수 있습니다.";
        if (!(await inlineConfirm(tr, `접근 키 "${k.name}"의 권한을 바꿀까요? ${note}`, label, { trigger: toggle }))) return;
        if (await act(() => api("PUT", `/api/keys/${encodeURIComponent(k.id)}`, { chat_read: !k.chat_read }), label)) loadApiKeys();
      } });
      actions.prepend(toggle);
    }
    tr.append(actions);
    return tr;
  }));
  $("apikeys-form").querySelector("button[type=submit]").disabled = info.keys.length >= info.max;
  $("apikeys-result").textContent = info.keys.length >= info.max ? `키는 ${info.max}개까지 만들 수 있습니다.` : "";
}

async function issueApiKey(event) {
  event.preventDefault();
  const form = event.target;
  const body = { name: form.name.value.trim(), scope: form.scope.value, expiry: form.expiry.value, chat_read: Boolean(form.querySelector("#chat-key")?.checked) };
  const btn = form.querySelector("button[type=submit]");
  if (!(await inlineConfirm(form.querySelector(".form-actions") || form, APIKEY_CONFIRM[body.scope] + (body.chat_read ? " 채팅 기록과 닉네임을 조회하고 사용자 식별값과 후원 정보가 포함된 보관용 사본을 받을 수 있습니다." : ""), "발급", { trigger: btn }))) return;
  const res = await act(() => api("POST", "/api/keys", body), "접근 키를 발급했습니다");
  if (!res) return;
  form.reset();
  $("apikeys-value").textContent = res.value; // 이 화면을 떠나면 다시 볼 수 없다
  $("apikeys-new").hidden = false;
  loadApiKeys();
}

async function revokeApiKey(k, btn, row) {
  const ok = await inlineConfirm(row || $("apikeys-table"),
    `접근 키 "${k.name}"을(를) 폐기할까요? 이 키를 쓰는 프로그램은 곧바로 접근할 수 없게 됩니다.`,
    "폐기", { danger: true, trigger: btn || row });
  if (!ok) return;
  if (await act(() => api("DELETE", `/api/keys/${encodeURIComponent(k.id)}`), "접근 키를 폐기했습니다")) loadApiKeys();
}

function copyApiKey() {
  // 값을 고른 뒤 브라우저의 복사 명령을 쓴다(되지 않으면 골라 둔 채로 두어 직접 복사하게 한다)
  const range = document.createRange();
  range.selectNodeContents($("apikeys-value"));
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(range);
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  if (ok) toast("복사했습니다"); else toast("값을 골라 두었습니다. 직접 복사해 주십시오", true);
}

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
    const resp = await fetch("/api/logs/export", {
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

// ---- 일반 서브탭: 플랫폼(켜기·끄기), 공통(무관 확장), 켜진 플랫폼(이 플랫폼의 확장·감시 주기·외부 도구) ----
async function refreshPlatformsAndTools() {
  const [pInfo, tInfo, eInfo] = await Promise.all([
    api("GET", "/api/platforms").catch(() => null),
    api("GET", "/api/tools").catch(() => null),
    api("GET", "/api/extensions").catch(() => null),
  ]);
  if (pInfo && Array.isArray(pInfo.platforms)) platforms = pInfo.platforms;
  toolsLoaded = (tInfo && Array.isArray(tInfo.tools)) ? tInfo.tools : [];
  if (eInfo && Array.isArray(eInfo.extensions)) {
    extensionsInfo = eInfo;
    syncExtDraft(false);
  }
  renderGeneralSubtabs();
  renderGeneralPanels();
}

function renderGeneralSubtabs() {
  const bar = $("general-subtabs");
  if (!bar) return;
  for (const btn of [...bar.querySelectorAll("[data-dynamic-plat]")]) btn.remove();
  for (const p of usablePlatforms()) {
    const btn = el("button", {
      class: "subtab", id: `gstab-${p.id}`, type: "button", role: "tab",
      dataset: { gstab: p.id, dynamicPlat: "1" }, "aria-controls": `gspanel-${p.id}`,
      "aria-selected": "false", tabindex: "-1", text: p.name,
    });
    btn.addEventListener("click", (ev) => selectGeneralPart(p.id, { trigger: ev.currentTarget }));
    bar.append(btn);
  }
  if (!generalParts().includes(generalPart)) generalPart = "main";
  syncGeneralTabAttrs();
}

function renderPlatformList() {
  const listHost = $("platform-list-host");
  if (!listHost) return;
  const notice = disabledTabNotice
    ? el("p", { id: "platform-disabled-notice", class: "banner inline", role: "status", text: disabledTabNotice })
    : null;
  const rows = platforms.length
    ? [el("section", { class: "panel platform-list-panel" }, ...platforms.map(platformStatusSection))]
    : [el("p", { class: "muted", text: "등록된 플랫폼이 없습니다" })];
  listHost.replaceChildren(...(notice ? [notice, ...rows] : rows));
}

function renderGeneralPanels() {
  renderPlatformList();
  const commonHost = $("common-card-host");
  if (commonHost) commonHost.replaceChildren(commonCard());
  const dynHost = $("general-platform-panels");
  if (dynHost) {
    dynHost.replaceChildren(...usablePlatforms().map((p) => el("div", {
      id: `gspanel-${p.id}`, class: "subpanel inner-subpanel", role: "tabpanel",
      "aria-labelledby": `gstab-${p.id}`, tabindex: "0", hidden: generalPart !== p.id,
    }, platformCard(p))));
  }
  syncGeneralTabAttrs();
}

function commonCard() {
  const commonExts = extensionList().filter((x) => extensionGroupKey(x) === "common");
  const body = commonExts.length
    ? extensionsFormSection(commonExts, "common", false)
    : el("p", { class: "muted", text: "등록된 공통 확장이 없습니다." });
  return el("section", {
    class: "panel platform-card", id: "plat-card-common", dataset: { platform: "common" },
  },
  el("div", { class: "platform-card-head" }, el("h2", { text: "공통" })),
  body);
}

function platformCard(p) {
  const on = p.enabled !== false;
  const children = [];
  const myExts = extensionList().filter((x) => extensionGroupKey(x) === p.id);
  if (myExts.length) {
    children.push(el("div", { class: `platform-extensions${on ? "" : " is-off"}`, dataset: { extGroup: p.id } },
      el("h3", { text: "이 플랫폼의 확장" }),
      on ? null : el("p", { class: "muted platform-note-off", text: "먼저 이 플랫폼을 켜야 합니다." }),
      extensionsFormSection(myExts, p.id, !on)));
  }
  if (p.gate) children.push(platformGateSection(p));
  const myTools = toolsLoaded.filter((t) => t.platform === p.id);
  if (myTools.length) {
    children.push(el("div", { class: "platform-tools" },
      el("h3", { text: "외부 도구" }),
      ...myTools.map(toolPanel)));
  }
  if (!children.length) children.push(el("p", { class: "muted", text: "이 플랫폼에 설정할 항목이 없습니다." }));
  return el("section", {
    class: "panel platform-card", id: `plat-card-${p.id}`, dataset: { platform: p.id },
  }, ...children);
}

function platformStatusSection(p) {
  const n = p.notice || {};
  const on = p.enabled !== false;
  const result = el("span", { class: "muted", dataset: { result: "" } });
  // 끌 수 없는 까닭은 오류가 아니라 안내라서 경고색 글로, 요청이 실패한 까닭만 오류색으로 보인다
  const blockNote = el("p", { class: "platform-note", text: (on && p.disable_blocked) || "", hidden: !(on && p.disable_blocked) });
  const cardErr = el("p", { class: "form-error platform-error", role: "alert", hidden: true });
  // 켜짐·꺼짐은 제목 옆 배지가 보이므로, 따로 적을 까닭이 있을 때만 상태 글을 둔다
  const status = !on && n.blocked ? `켤 수 없습니다: ${n.blocked}` : "";
  const canToggle = Boolean(p.opt_in || p.opt_out);
  let btn = null;
  let actions = null;
  if (canToggle) {
    if (on) {
      btn = el("button", {
        class: "btn", type: "button", text: n.disable_label || "끄기",
        disabled: Boolean(p.disable_blocked),
        title: p.disable_blocked || "",
        onclick: async () => {
          const ok = await inlineConfirm(actions, n.disable_confirm || "끌까요?", n.disable_label || "끄기", {
            danger: true, trigger: btn,
          });
          if (!ok) return;
          cardErr.hidden = true;
          try {
            await api("POST", `/api/platforms/${encodeURIComponent(p.id)}/disable`);
            location.reload();
          } catch (e) {
            cardErr.textContent = e.message;
            cardErr.hidden = false;
            toast(e.message, true);
          }
        },
      });
    } else if (!n.blocked) {
      btn = el("button", {
        class: "btn primary", type: "button", text: n.enable_label || "사용",
        onclick: async () => {
          if (p.opt_in) {
            openOptInNotice(p, result);
            return;
          }
          const ok = await inlineConfirm(actions, n.enable_confirm || `${p.name}을(를) 켤까요?`, n.enable_label || "켜기", {
            trigger: btn,
          });
          if (!ok) return;
          cardErr.hidden = true;
          try {
            await api("POST", `/api/platforms/${encodeURIComponent(p.id)}/enable`, { agree: true });
            location.reload();
          } catch (e) {
            cardErr.textContent = e.message;
            cardErr.hidden = false;
            toast(e.message, true);
          }
        },
      });
    }
    if (btn) actions = el("div", { class: "row form-actions" }, btn, result);
  }
  return el("div", { class: "optin-row", dataset: { optin: p.id } },
    el("div", { class: "platform-card-head" },
      el("h2", { text: p.name }),
      el("span", { class: on ? "badge ok" : "badge", text: on ? "켜짐" : "꺼짐" })),
    status ? el("p", { class: "muted platform-status", text: status }) : null,
    actions,
    blockNote,
    cardErr);
}

function platformGateSection(p) {
  const on = p.enabled !== false;
  const g = p.gate;
  const scan = el("input", { type: "number", min: "10", max: "3600", step: "1",
    "aria-label": `${p.name} 스캔 주기(초)`, disabled: !on });
  const gap = el("input", { type: "number", min: "1", max: "600", step: "0.5",
    "aria-label": `${p.name} 채널 사이 간격(초)`, disabled: !on });
  scan.value = g.scan;
  gap.value = g.gap;
  const warn = (text) => el("p", { class: "form-error field-note", text, hidden: !text });
  const scanWarn = warn(g.warnings.scan);
  const gapWarn = warn(g.warnings.gap);
  const cycle = el("p", { class: "muted field-note",
    text: `지금 감시 중인 채널 ${g.channels}개: 한 바퀴 약 ${g.cycle}초${g.note ? ` · ${g.note}` : ""}` });
  const result = el("span", { class: "muted" });
  const save = el("button", { class: "btn primary", type: "button", text: "저장", disabled: !on });
  const actions = el("div", { class: "row form-actions" }, save, result);
  save.addEventListener("click", async () => {
    const body = { scan: Number(scan.value), gap: Number(gap.value) };
    // 경고 범위로 저장하려 하면 확인을 받는다
    if ((body.scan <= 30 || body.gap < 5) && !(await inlineConfirm(actions, p.gate_warning, "저장", { danger: true, trigger: save }))) return;
    const res = await act(() => api("PUT", `/api/platforms/${encodeURIComponent(p.id)}/gate`, body), "다음 바퀴부터 적용합니다");
    if (res) { p.gate = res; refreshPlatformsAndTools(); }
  });
  return el("div", { class: `gate-row platform-gate${on ? "" : " is-off"}`, dataset: { gate: p.id } },
    el("h3", { text: "감시 주기" }),
    on ? null : el("p", { class: "muted platform-note-off", text: "켜면 적용됩니다." }),
    el("div", { class: "grid" }, el("label", {}, "스캔 주기(초, 10~3600)", scan, scanWarn),
      el("label", {}, "채널 사이 간격(초, 1~600)", gap, gapWarn)),
    cycle, actions);
}

// 고지 창. 동의하면 서버가 자체 점검을 하고 통과해야 켜진다
function openOptInNotice(p, result) {
  const n = p.notice || {};
  const dialog = el("dialog", { class: "notice-dialog", "aria-label": n.title || p.name });
  const agree = el("button", { class: "btn primary", type: "button", text: n.agree_label || "동의하고 켜기" });
  const cancel = el("button", { class: "btn", type: "button", text: "취소", onclick: () => dialog.close() });
  const error = el("p", { class: "form-error", role: "alert", hidden: true });
  agree.addEventListener("click", async () => {
    agree.disabled = true;
    error.hidden = true;
    result.textContent = "점검 중…";
    try {
      await api("POST", `/api/platforms/${encodeURIComponent(p.id)}/enable`, { agree: true });
      dialog.close();
      location.reload();
    } catch (e) {
      error.textContent = e.message;
      error.hidden = false;
      result.textContent = "";
      agree.disabled = false;
    }
  });
  dialog.append(el("h2", { text: n.title || p.name }),
    el("ul", {}, ...(n.lines || []).map((line) => el("li", { text: line }))),
    error, el("div", { class: "row end" }, cancel, agree));
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
}

// ---- 외부 도구. 지금 쓰는 판과 출처, 기본 판, 받아 두고 아직 적용되지 않은 판, 마지막 갱신 ----
function toolPanel(t) {
  const kv = (label, value) => el("div", { class: "kv" }, el("span", { text: label }), el("span", { text: value || "—" }));
  const last = t.last_update
    ? `${formatWhen(t.last_update.at, { seconds: true })} · ${t.last_update.message || t.last_update.result}` : "";
  const result = el("span", { class: "muted", dataset: { result: "" } });
  const btnRow = t.actions && t.actions.length ? el("div", { class: "row" }) : null;
  const buttons = (t.actions || []).map((a) => {
    const b = el("button", {
      class: a.id === "update" ? "btn primary" : "btn", type: "button", text: a.label, disabled: t.running || null,
      onclick: async () => {
        if (!(await inlineConfirm(btnRow, a.confirm, a.label, { trigger: b }))) return;
        b.disabled = true;
        result.textContent = a.id === "update" ? "받는 중…(1분쯤 걸릴 수 있습니다)" : "되돌리는 중…";
        const r = await act(() => api("POST", `/api/tools/${encodeURIComponent(t.name)}/${a.id}`));
        result.textContent = r ? r.message : "";
        refreshPlatformsAndTools();
      },
    });
    return b;
  });
  if (btnRow) btnRow.append(...buttons, result);
  return el("section", { class: "panel", dataset: { tool: t.name } },
    el("h4", { text: t.name }),
    el("div", { class: "kvs" },
      kv("지금 쓰는 판", t.version ? `${t.version} (${t.source})` : t.source),
      kv("설치된 기본 판", t.default_version),
      kv("받아 두고 아직 적용되지 않은 판", t.pending ? `${t.pending} · 다음 서버 시작부터 적용됩니다` : ""),
      kv("마지막 갱신", last)),
    t.note ? el("p", { class: "muted", text: t.note }) : null,
    t.enabled ? null : el("p", { class: "muted", text: "교체 기능이 꺼져 있습니다(환경변수). 설치된 판만 씁니다." }),
    btnRow);
}

// ---- 확장 켜고 끄기 ----
// requires_platforms를 기준으로 공통 또는 해당 플랫폼 카드 안에 배치한다. 바꾸면 다음 서버 시작부터 먹는다
let extDraft = {};

function extensionList() {
  return (extensionsInfo && Array.isArray(extensionsInfo.extensions)) ? extensionsInfo.extensions : [];
}

function extDirty() {
  return extensionList().some((x) => Boolean(extDraft[x.name]) !== Boolean(x.enabled));
}

function syncExtDraft(force = false) {
  if (!force && extDirty()) return;
  extDraft = Object.fromEntries(extensionList().map((x) => [x.name, Boolean(x.enabled)]));
}

function extensionGroupKey(x) {
  const ids = Array.isArray(x.requires_platform_ids)
    ? x.requires_platform_ids
    : (x.requires_platforms || []).map((name) => {
        const found = platforms.find((p) => p.id === name || p.name === name);
        return found ? found.id : name;
      });
  if (ids.length === 1 && platforms.some((p) => p.id === ids[0])) return ids[0];
  return "common";
}

function groupLabel(key) {
  if (key === "common") return "공통";
  const found = platforms.find((p) => p.id === key);
  return found ? found.name : key;
}

function extensionLocationLabel(ext, fromGroupKey) {
  const targetKey = extensionGroupKey(ext);
  const title = ext.title || ext.name;
  return targetKey !== fromGroupKey ? `${groupLabel(targetKey)} › ${title}` : title;
}

function extensionBox(name) {
  const root = $("spanel-general");
  return root ? root.querySelector(`.extensions-list input[name="${name}"]`) : null;
}

function extensionsFormSection(exts, groupKey, disabled = false) {
  const list = extensionList();
  const titles = Object.fromEntries(list.map((x) => [x.name, x.title || x.name]));
  const items = exts.map((x) => {
    const box = el("input", { type: "checkbox", name: x.name, disabled });
    box.checked = Boolean(extDraft[x.name]);
    // 필요한 확장이 꺼져 있으면 켤 수 없고, 다른 확장이 필요로 하는 확장을 끄면 함께 꺼진다고 묻는다
    box.addEventListener("change", () => onExtensionToggle(box, x, list, groupKey));
    const needs = x.requires.length ? `필요한 확장: ${x.requires.map((n) => {
      const dep = list.find((item) => item.name === n);
      return dep ? extensionLocationLabel(dep, groupKey) : (titles[n] || n);
    }).join(", ")}` : "";
    const reqPlatforms = groupKey === "common" && (x.requires_platforms || []).length
      ? `필요한 플랫폼: ${x.requires_platforms.join(", ")}` : ""; //
    return el("div", { class: "ext-row", dataset: { ext: x.name } },
      el("label", { class: "check" }, box, `${x.title} ${x.version}`),
      el("p", { class: "muted ext-desc", text: [x.description, needs, reqPlatforms].filter(Boolean).join(" ") }));
  });
  // 저장한 설정이 아직 서버에 적용되지 않았을 때만 안내한다(켜고 끄는 규칙은 저장할 때 확인 줄로 묻는다)
  const noteText = extensionsInfo && extensionsInfo.restart_needed
    ? "저장한 확장 설정이 아직 적용되지 않았습니다. 서버를 다시 시작하면 적용됩니다." : "";
  const form = el("form", { class: "extensions-form", autocomplete: "off" },
    el("div", { class: "extensions-list grid" }, ...items),
    el("p", { id: "extensions-note", class: "muted extensions-note", text: noteText, hidden: !noteText }),
    el("div", { class: "row form-actions" },
      el("button", { class: "btn primary", type: "submit", text: "확장 설정 저장", disabled })));
  form.addEventListener("submit", saveExtensions);
  return form;
}

async function onExtensionToggle(box, ext, list, currentGroupKey) {
  const titles = Object.fromEntries(list.map((x) => [x.name, x.title || x.name]));
  const ref = (name) => {
    const target = list.find((item) => item.name === name);
    return target ? extensionLocationLabel(target, currentGroupKey) : (titles[name] || name);
  };
  if (box.checked) {
    cancelInlineConfirmFor(box);
    const missing = ext.requires.filter((n) => !extDraft[n]);
    if (missing.length) {
      box.checked = false;
      extDraft[ext.name] = false;
      toast(`${ext.title} 확장은 ${missing.map(ref).join(", ")} 확장이 켜져 있어야 켤 수 있습니다`, true);
      return;
    }
    extDraft[ext.name] = true;
    return;
  }
  const dependents = [];
  const todo = [ext.name];
  while (todo.length) {
    const cur = todo.pop();
    for (const x of list) {
      if (x.requires.includes(cur) && extDraft[x.name] && !dependents.includes(x.name)) {
        dependents.push(x.name);
        todo.push(x.name);
      }
    }
  }
  if (!dependents.length) {
    extDraft[ext.name] = false;
    return;
  }
  const ok = await inlineConfirm(box.closest(".ext-row") || box.closest("label"),
    `${ext.title} 확장을 끄면 ${dependents.map(ref).join(", ")} 확장도 함께 꺼집니다. 끌까요?`,
    "함께 끄기", { danger: true, trigger: box });
  if (!ok) {
    box.checked = true;
    extDraft[ext.name] = true;
    return;
  }
  extDraft[ext.name] = false;
  for (const name of dependents) {
    extDraft[name] = false;
    const depBox = extensionBox(name);
    if (depBox) depBox.checked = false;
  }
}

async function saveExtensions(event) {
  event.preventDefault();
  const enabled = extensionList().filter((x) => Boolean(extDraft[x.name])).map((x) => x.name);
  const submit = event.submitter || event.target.querySelector("button[type=submit]");
  const ok = await inlineConfirm(submit.closest(".form-actions") || submit,
    "확장을 켜거나 끈 것은 서버를 다시 시작해야 적용됩니다. 지금은 설정만 저장하고, 다음에 서버가 시작될 때 반영됩니다. 저장할까요?",
    "저장", { trigger: submit });
  if (!ok) return;
  const info = await act(() => api("PUT", "/api/extensions", { enabled }), "확장 설정을 저장했습니다. 서버를 다시 시작하면 적용됩니다");
  if (info) {
    extensionsInfo = info;
    syncExtDraft(true);
    renderGeneralPanels();
  }
}

function bindSettings() {
  // 타임머신을 쓰는 플랫폼이 없으면 설정의 타임머신 묶음을 감춘다
  $("settings-timemachine").hidden = platforms.length > 0 && !platforms.some((p) => p.features.timemachine);
  // 되감기를 쓰지 않는 플랫폼(켜진 것)의 채널에는 되감기 설정이 적용되지 않는다
  const noRewind = usablePlatforms().filter((p) => !p.features.rewind && !p.features.timemachine).map((p) => p.name);
  $("rewind-note").textContent = noRewind.length ? `되감기는 ${noRewind.join("·")} 채널에는 적용되지 않습니다(재생목록이 짧아 라이브 끝에서 시작합니다).` : "";
  $("rewind-note").hidden = !noRewind.length;
  bindSettingsTabs();
  $("telegram-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    const body = {};
    for (const key of ["bot_token", "chat_id"]) if (form[key].value.trim()) body[key] = form[key].value.trim();
    if (!Object.keys(body).length) { toast("바꿀 값을 입력하십시오", true); return; }
    const result = await act(() => api("PUT", "/api/notify/secret", body), "텔레그램 값을 저장했습니다");
    form.reset();
    if (result) {
      const payload = await act(() => api("GET", "/api/settings"));
      if (payload) fillSettings(payload, "notify"); // 다른 탭에서 고치던 값은 그대로 둔다
    }
  });
  $("tg-test").addEventListener("click", async () => {
    $("tg-result").textContent = "보내는 중…";
    const result = await act(() => api("POST", "/api/notify/test"));
    $("tg-result").textContent = result ? (result.ok ? "테스트 알림을 보냈습니다" : `실패: ${result.detail}`) : "";
  });
  $("export-form").addEventListener("submit", exportLogs);
  $("export-strict").addEventListener("change", confirmStrictExport);
  $("password-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    if (form.new.value !== form.confirm.value) { toast("새 비밀번호가 서로 다릅니다", true); return; }
    holdLogin(); // 바꾸는 순간 세션이 끊긴다. 안내를 보여 줄 때까지 다른 조회의 401로 넘어가지 않는다
    const res = await act(() => api("POST", "/api/account/password", { current: form.current.value, new: form.new.value,
      revoke_keys: !!(form.revoke_keys && form.revoke_keys.checked) }, { own401: true }));
    form.reset();
    if (!res) releaseLogin(false); // 바꾸지 못했다. 그 사이 세션이 끊겼으면 여기서 넘어간다
    if (res) {
      stopRefresh(); // 끊긴 세션으로 더 조회하지 않는다
      const submitBtn = form.querySelector("button[type=submit]");
      if (submitBtn) submitBtn.disabled = true;
      const pwRes = $("password-result");
      if (pwRes) {
        pwRes.setAttribute("role", "alert");
        pwRes.textContent = "비밀번호를 바꿨습니다. 다시 로그인하십시오.";
      }
      setTimeout(() => releaseLogin(true), 800);
    }
  });
  $("apikeys-form").addEventListener("submit", issueApiKey);
  $("apikeys-copy").addEventListener("click", copyApiKey);
  syncExtDraft(true);
  renderGeneralSubtabs();
  renderGeneralPanels();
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
      if (top === "record") recordSub.apply(sub, { push: false });
      else if (top === "account") applyAccountSub(sub, { push: false, force: !viaHashChange });
      else if (top === "general") applyGeneralSub(sub, { push: false, force: !viaHashChange });
      else if (top === "about") aboutSub.apply(sub, { push: false });
      else if (SETTINGS_EXT_PARTS[top] && SETTINGS_EXT_PARTS[top].fromHash) SETTINGS_EXT_PARTS[top].fromHash(sub);
    }
  },
  async hashChange(part) {
    const [top, sub] = parsePartPath(part);
    if (top === settingsPart) {
      if (top === "record") {
        recordSub.apply(sub, { push: false });
      } else if (top === "account") {
        const ok = await applyAccountSub(sub, { push: false, trigger: `hash:settings/${part}` });
        if (!ok) history.replaceState(null, "", location.pathname + settingsHash());
      } else if (top === "general") {
        const ok = await applyGeneralSub(sub, { push: false, trigger: `hash:settings/${part}` });
        if (!ok) history.replaceState(null, "", location.pathname + settingsHash());
      } else if (top === "about") {
        aboutSub.apply(sub, { push: false });
      } else if (SETTINGS_EXT_PARTS[top] && SETTINGS_EXT_PARTS[top].hashChange) SETTINGS_EXT_PARTS[top].hashChange(sub);
      else if (!(await selectSettingsPart(top))) history.replaceState(null, "", location.pathname + settingsHash());
      return;
    }
    if (SETTINGS_PARTS.includes(top) && partDirty(settingsPart)) {
      history.replaceState(null, "", location.pathname + settingsHash());
      const ok = await confirmLeavePart(settingsPart, `hash:settings/${part}`);
      if (!ok) return;
    }
    if (top === "record") recordSub.apply(sub, { push: false });
    else if (top === "account") await applyAccountSub(sub, { push: false, force: true });
    else if (top === "general") await applyGeneralSub(sub, { push: false, force: true });
    else if (top === "about") aboutSub.apply(sub, { push: false });
    else if (SETTINGS_EXT_PARTS[top] && SETTINGS_EXT_PARTS[top].fromHash) SETTINGS_EXT_PARTS[top].fromHash(sub);
    if (!(await selectSettingsPart(top, { force: true }))) history.replaceState(null, "", location.pathname + settingsHash());
  },
});
