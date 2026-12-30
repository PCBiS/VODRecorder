"use strict";
// 설정 화면의 플랫폼 몫: 녹화(마무리, 합치기, 파일 이름), 일반의 플랫폼·공통·플랫폼별 서브탭(확장, 감시 주기, 외부 도구).
// 틀은 settings.js다. settings-hub.js의 함수를 부르지 않는다.

// ---- 녹화 ----
let patternProblem = null; // 저장된 패턴을 쓸 수 없어 기본 패턴을 쓰는 중이면 {stored, reason}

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

// 지원하는 플랫폼에서만 켜기와 길이 두 칸씩 만든다. 동의 표시는 켤 때만 보낸다.
const PAST_OPTIONS = [
  { name: "past_fill", value: "past_fill_seconds", label: "끊긴 구간 메우기", unit: "최대 길이(초)", max: 3600 },
  { name: "past_start", value: "past_start_hours", label: "방송 처음부터 녹화", unit: "최대 길이(시간)", max: 24 },
];

function bindPastOptions() {
  const platform = usablePlatforms().find((p) => p.features.past_segments);
  for (const o of PAST_OPTIONS) {
    const notice = platform?.[`${o.name}_notice`];
    if (!notice) continue;
    const toggle = el("input", { type: "checkbox", name: `${o.name}_enabled` });
    const length = el("input", { type: "number", name: o.value, min: 1, max: o.max, required: true, disabled: true });
    $("settings-timemachine").before(el("div", { class: "grid" },
      el("label", { class: "check beside" }, toggle, o.label),
      el("label", {}, o.unit, length)));
    toggle.addEventListener("change", () => {
      const enable = toggle.checked;
      delete toggle.dataset.agreed;
      toggle.checked = false;
      length.disabled = true;
      length.value = "";
      if (!enable) return;
      const { dialog, agree } = showNotice(notice);
      agree.addEventListener("click", () => {
        toggle.dataset.agreed = "yes";
        toggle.checked = true;
        length.disabled = false;
        length.value = o.max;
        dialog.close();
      });
    });
  }
}

function pastValues(f) {
  const out = {};
  for (const o of PAST_OPTIONS) {
    const toggle = f[`${o.name}_enabled`];
    if (!toggle) continue;
    out[o.value] = toggle.checked ? Number(f[o.value].value) : 0;
    if (out[o.value] && !partBase.record?.[o.value] && toggle.dataset.agreed === "yes") out[`${o.name}_agree`] = true;
  }
  return out;
}

const recordSub = makeSimpleSub({ outer: "record", parts: ["main", "merge", "name"], tabPrefix: "rstab", panelPrefix: "rspanel" });

registerSettingsPart("record", {
  ...recordSub,
  form: "settings-form",
  example() {
    const f = $("settings-form");
    for (const o of PAST_OPTIONS) if (f[o.value]) f[o.value].disabled = !f[`${o.name}_enabled`].checked;
    showFilenameExample();
  },
  values: (f) => ({
    min_free_bytes: Math.round(Number(f.min_free_gib.value) * 1024 ** 3),
    timemachine_enabled: f.timemachine_enabled.checked,
    rewind_seconds: Number(f.rewind_seconds.value),
    ...pastValues(f),
    remux_enabled: f.remux_enabled.checked,
    delete_original: f.delete_original.checked,
    merge_auto: f.merge_auto.checked,
    merge_pause_mode: f.merge_pause_mode.value,
    merge_fragment_auto_delete: f.merge_fragment_auto_delete.checked,
    merge_fragment_delete_days: Number(f.merge_fragment_delete_days.value),
    filename_pattern: f.filename_pattern.value,
    filename_date_format: f.filename_date_format.value,
    filename_time_format: f.filename_time_format.value,
  }),
  fill(f, s) {
    f.min_free_gib.value = gib(s.min_free_bytes);
    f.timemachine_enabled.checked = s.timemachine_enabled;
    f.rewind_seconds.value = s.rewind_seconds;
    for (const o of PAST_OPTIONS) {
      if (!f[o.value]) continue;
      f[`${o.name}_enabled`].checked = s[o.value] > 0;
      f[o.value].disabled = !(s[o.value] > 0);
      f[o.value].value = s[o.value] || "";
    }
    f.remux_enabled.checked = s.remux_enabled;
    f.delete_original.checked = s.delete_original;
    f.merge_auto.checked = Boolean(s.merge_auto);
    f.merge_pause_mode.value = s.merge_pause_mode || "global";
    f.merge_fragment_auto_delete.checked = Boolean(s.merge_fragment_auto_delete);
    f.merge_fragment_delete_days.value = s.merge_fragment_delete_days ?? 30;
    // 저장된 패턴을 쓸 수 없으면 칸에는 저장된 값을 보이고 기본 패턴을 쓰고 있다고 알린다
    f.filename_pattern.value = patternProblem ? patternProblem.stored : s.filename_pattern;
    if (patternProblem) partBase.record = { ...s, filename_pattern: patternProblem.stored };
    const note = $("filename-pattern-problem");
    note.hidden = !patternProblem;
    note.textContent = patternProblem ? `모르는 토큰이 있어 기본 패턴을 쓰고 있습니다(${patternProblem.reason}). 기본 패턴: ${s.filename_pattern}` : "";
    f.filename_date_format.value = s.filename_date_format;
    f.filename_time_format.value = s.filename_time_format;
    showFilenameExample();
  },
  received(payload) {
    patternProblem = payload.filename_pattern_problem || null;
  },
  confirmSave(changes, form) {
    const days = Number(changes.merge_fragment_delete_days);
    if (!(days > 3650)) return null;
    const field = form.elements.merge_fragment_delete_days;
    return { value: days, field, host: field.closest("label") || field, label: "이대로 저장",
      text: `조각 보관 기간을 ${days}일(약 ${Math.round(days / 365)}년)로 저장할까요? 10년이 넘습니다. 오래 남기려면 0(무제한 보관)을 쓸 수 있습니다.` };
  },
  bind() {
    bindPastOptions();
    // 되감기·타임머신을 쓰는 플랫폼이 없으면 묶음을 감추고, 타임머신만 없으면 그 체크 상자와 제목을 맞춘다
    const hasTimemachine = platforms.length === 0 || platforms.some((p) => p.features.timemachine);
    const hasRewind = platforms.length === 0 || platforms.some((p) => p.features.timemachine || p.features.rewind || p.features.live_rewind);
    const tmBox = $("settings-timemachine");
    tmBox.hidden = !hasRewind;
    const tmCheck = $("settings-form").timemachine_enabled.closest("label");
    if (tmCheck) tmCheck.hidden = !hasTimemachine;
    const tmTitle = tmBox.querySelector("h2");
    if (tmTitle) tmTitle.textContent = hasTimemachine ? "타임머신" : "되감기";
    // 되감기를 쓰지 않는 플랫폼(켜진 것)의 채널에는 되감기 설정이 적용되지 않는다
    const noRewind = usablePlatforms().filter((p) => !p.features.rewind && !p.features.live_rewind && !p.features.timemachine).map((p) => p.name);
    $("rewind-note").textContent = noRewind.length ? `되감기는 ${noRewind.join("·")} 채널에는 적용되지 않습니다(재생목록이 짧아 라이브 끝에서 시작합니다).` : "";
    $("rewind-note").hidden = !noRewind.length;
    recordSub.bind("record-subtabs");
    const rf = $("settings-form");
    // 숨은 안쪽 서브탭 칸의 검증 오류면 그 탭으로 먼저 옮겨 오류 안내를 보인다
    let invalidQueued = false;
    rf.addEventListener("invalid", (ev) => {
      const panel = ev.target.closest("#settings-form .inner-subpanel");
      if (!panel || !panel.hidden) return;
      ev.preventDefault();
      if (invalidQueued) return;
      invalidQueued = true;
      const part = panel.id.replace(/^rspanel-/, "");
      recordSub.fromHash(part, { push: false });
      const target = ev.target;
      setTimeout(() => {
        invalidQueued = false;
        target.reportValidity();
      }, 0);
    }, true);
    for (const name of ["filename_pattern", "filename_date_format", "filename_time_format"]) {
      rf[name].addEventListener(name === "filename_pattern" ? "input" : "change", showFilenameExample);
    }
  },
});

// ---- 일반 서브탭: 플랫폼(켜기·끄기), 공통(무관 확장), 켜진 플랫폼(이 플랫폼의 확장·감시 주기·외부 도구) ----
// 플랫폼 켜고 끄기는 허브에 물린 화면에 없다
const STATIC_GENERAL_PARTS = ["main", "platform", "common"].filter((name) => $(`gstab-${name}`));
let generalPart = "main";
let disabledTabNotice = "";
let toolsLoaded = [];
let generalNavSeq = 0;

function generalParts() {
  return [...STATIC_GENERAL_PARTS, ...usablePlatforms().map((p) => p.id)];
}

function generalHash() {
  return generalPart === "main" ? "general" : `general/${encodeURIComponent(generalPart)}`;
}

function isExtSubtab(part) {
  return part === "common" || usablePlatforms().some((p) => p.id === part);
}

function generalSubDirty(part, nextPart) {
  if (part === "main") return settingsFormDirty("general");
  if (isExtSubtab(part) && !isExtSubtab(nextPart)) return extDirty();
  return false;
}

function discardGeneralSub(part) {
  if (part === "main") discardSettingsForm("general");
  if (isExtSubtab(part)) {
    dropExtEdits();
    renderGeneralPanels();
  }
}

function confirmLeaveGeneralPart(part, trigger) {
  return confirmLeaveInnerPart("general-subtabs", () => discardGeneralSub(part), trigger);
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

  if (!generalParts().includes(target)) { // 플랫폼 켜고 끄기가 없는 화면
    target = "main";
    normalize = true;
  }
  const ok = await selectGeneralPart(target, { push, force, trigger, notice: nextNotice });
  if (ok && normalize && currentView === "settings" && settingsPart === "general") {
    history.replaceState(null, "", location.pathname + settingsHash());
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
        for (const box of p.querySelectorAll(".extensions-list input")) {
          // 확인 줄의 답을 기다리는 상자는 초안이 아직 바뀌기 전이므로 건드리지 않는다
          if (!(activeInlineConfirm && activeInlineConfirm.trigger === box)) box.checked = extOn(box.name);
        }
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
    history.pushState(null, "", location.pathname + settingsHash());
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

async function refreshPlatformsAndTools() {
  const applyPlatforms = settingsReadOrder.start("platforms");
  const applyTools = settingsReadOrder.start("tools");
  const applyExtensions = settingsReadOrder.start("extensions");
  await Promise.all([
    (async () => {
      const [pInfo, tInfo] = await Promise.all([
        api("GET", "/api/platforms").catch(() => null),
        api("GET", "/api/tools").catch(() => null),
      ]);
      const platformsChanged = Array.isArray(pInfo?.platforms) && applyPlatforms();
      const toolsChanged = Array.isArray(tInfo?.tools) && applyTools();
      if (platformsChanged) {
        platforms = pInfo.platforms;
        renderGeneralSubtabs();
      }
      if (toolsChanged) toolsLoaded = tInfo.tools;
      if (platformsChanged || toolsChanged) renderGeneralPanels({ onlyChanged: true });
    })(),
    (async () => {
      const info = await api("GET", "/api/extensions").catch(() => null);
      if (!Array.isArray(info?.extensions) || !applyExtensions()) return;
      extensionsInfo = info;
      reconcileExtEdits();
      renderGeneralPanels({ onlyChanged: true });
    })(),
  ]);
}

function renderGeneralSubtabs() {
  const bar = $("general-subtabs");
  if (!bar) return;
  const active = usablePlatforms();
  const existing = new Map([...bar.querySelectorAll("[data-dynamic-plat]")].map((btn) => [btn.dataset.gstab, btn]));
  const ids = new Set(active.map((p) => p.id));
  for (const [id, btn] of existing) if (!ids.has(id)) btn.remove();
  let tail = $(`gstab-${STATIC_GENERAL_PARTS.at(-1)}`);
  for (const p of active) {
    let btn = existing.get(p.id);
    if (!btn) {
      btn = el("button", {
        class: "subtab", id: `gstab-${p.id}`, type: "button", role: "tab",
        dataset: { gstab: p.id, dynamicPlat: "1" }, "aria-controls": `gspanel-${p.id}`,
        "aria-selected": "false", tabindex: "-1",
      });
      btn.addEventListener("click", (ev) => selectGeneralPart(p.id, { trigger: ev.currentTarget }));
    }
    if (btn.textContent !== p.name) btn.textContent = p.name;
    if (tail.nextElementSibling !== btn) tail.after(btn);
    tail = btn;
  }
  if (!generalParts().includes(generalPart)) generalPart = "main";
  syncGeneralTabAttrs();
}

// 플랫폼 목록의 한 줄이 읽는 값. platformStatusSection에는 이것만 넘기므로, 줄에 새 값을 쓰려면 여기에 더해야 그 값이 바뀔 때 다시 그린다
function platformRow(p) {
  const { id, name, enabled, opt_in, opt_out, disable_blocked, notice } = p;
  return { id, name, enabled, opt_in, opt_out, disable_blocked, notice };
}

let platformListDrawn = ""; // 지금 화면의 플랫폼 목록을 그린 값

function renderPlatformList() {
  const listHost = $("platform-list-host");
  if (!listHost) return;
  const items = platforms.map(platformRow);
  // 값이 그대로면 다시 그리지 않는다. 늦게 온 다시 읽기가 사용자가 연 확인 줄을 지우지 않는다
  const drawing = JSON.stringify([disabledTabNotice, items]);
  if (drawing === platformListDrawn) return;
  platformListDrawn = drawing;
  const notice = disabledTabNotice
    ? el("p", { id: "platform-disabled-notice", class: "banner inline", role: "status", text: disabledTabNotice })
    : null;
  const rows = items.length
    ? [el("section", { class: "panel platform-list-panel" }, ...items.map(platformStatusSection))]
    : [el("p", { class: "muted", text: "등록된 플랫폼이 없습니다" })];
  listHost.replaceChildren(...(notice ? [notice, ...rows] : rows));
}

let commonCardDrawn = ""; // 지금 화면의 공통 카드를 그린 값
const platformCardsDrawn = new Map(); // 플랫폼 id → 지금 화면의 그 패널을 그린 값

// onlyChanged는 서버에서 다시 읽은 뒤에 쓴다. 그릴 값이 그대로인 칸은 건드리지 않아 열린 확인 줄과 고치던 칸이 남는다.
// 화면 상태를 버리거나 저장한 뒤처럼 서버 값이 같아도 되돌려야 할 때는 주지 않는다
function renderGeneralPanels({ onlyChanged = false } = {}) {
  renderPlatformList();
  // 카드를 그리는 함수가 읽는 값. 확장 변경(extEdits)은 사용자가 화면에서 바꾼 것이라 넣지 않는다
  const names = platforms.map((p) => [p.id, p.name]);
  const commonHost = $("common-card-host");
  const common = JSON.stringify([extensionsInfo, names]);
  if (commonHost && !(onlyChanged && common === commonCardDrawn)) {
    commonCardDrawn = common;
    commonHost.replaceChildren(commonCard());
  }
  const dynHost = $("general-platform-panels");
  if (dynHost) {
    const usable = usablePlatforms();
    // 패널의 수나 순서가 달라지면 모두 새로 만든다
    const samePanels = onlyChanged && dynHost.children.length === usable.length
      && usable.every((p, i) => dynHost.children[i].id === `gspanel-${p.id}`);
    if (!samePanels) {
      dynHost.replaceChildren(...usable.map((p) => el("div", {
        id: `gspanel-${p.id}`, class: "subpanel inner-subpanel", role: "tabpanel",
        "aria-labelledby": `gstab-${p.id}`, tabindex: "0", hidden: generalPart !== p.id,
      })));
    }
    usable.forEach((p, i) => {
      // display는 도구의 시각 글 모양이다. 멈춤의 남은 시간(pause_left)은 읽을 때마다 줄고 패널에 보이지 않으므로 뺀다
      const drawing = JSON.stringify([p, toolsLoaded.filter((t) => t.platform === p.id), extensionsInfo, names, display],
        (key, value) => (key === "pause_left" ? undefined : value));
      if (samePanels && platformCardsDrawn.get(p.id) === drawing) return;
      platformCardsDrawn.set(p.id, drawing);
      dynHost.children[i].replaceChildren(platformCard(p));
    });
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
    if (res) {
      settingsReadOrder.invalidate("platforms");
      const current = platforms.find((item) => item.id === p.id);
      if (current) current.gate = res;
      refreshPlatformsAndTools();
    }
  });
  return el("div", { class: `gate-row platform-gate${on ? "" : " is-off"}`, dataset: { gate: p.id } },
    el("h3", { text: "감시 주기" }),
    on ? null : el("p", { class: "muted platform-note-off", text: "켜면 적용됩니다." }),
    el("div", { class: "grid" }, el("label", {}, "스캔 주기(초, 10~3600)", scan, scanWarn),
      el("label", {}, "채널 사이 간격(초, 1~600)", gap, gapWarn)),
    cycle, actions);
}

function showNotice(n, name = "") {
  const dialog = el("dialog", { class: "notice-dialog", "aria-label": n.title || name });
  const agree = el("button", { class: "btn primary", type: "button", text: n.agree_label || "동의하고 켜기" });
  const cancel = el("button", { class: "btn", type: "button", text: "취소", onclick: () => dialog.close() });
  const error = el("p", { class: "form-error", role: "alert", hidden: true });
  dialog.append(el("h2", { text: n.title || name }),
    el("ul", {}, ...(n.lines || []).map((line) => el("li", { text: line }))));
  if (n.url) dialog.append(el("p", {}, el("a", { href: n.url, target: "_blank", rel: "noopener", text: n.link_text })));
  dialog.append(error, el("div", { class: "row end" }, cancel, agree));
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
  cancel.focus();
  return { dialog, agree, error };
}

// 동의하면 서버가 자체 점검을 하고 통과해야 켜진다
function openOptInNotice(p, result) {
  const { dialog, agree, error } = showNotice(p.notice || {}, p.name);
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
        b.disabled = Boolean(t.running); // 다시 읽은 값이 같으면 패널을 다시 그리지 않으므로 여기서 푼다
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
let extEdits = {}; // 서버 값과 다른 사용자의 변경
let extSavingEdits = null; // 저장 중 서버의 옛 값으로 되돌린 변경도 지키는 기록

function extensionList() {
  return (extensionsInfo && Array.isArray(extensionsInfo.extensions)) ? extensionsInfo.extensions : [];
}

function extOn(name) {
  return Object.hasOwn(extEdits, name) ? extEdits[name] : Boolean(extensionList().find((x) => x.name === name)?.enabled);
}

function setExtEdit(name, value, userEdit = true) {
  if (userEdit && extSavingEdits) extSavingEdits[name] = value;
  const server = extensionList().find((x) => x.name === name);
  if (!server || Boolean(server.enabled) === value) delete extEdits[name];
  else extEdits[name] = value;
}

function extDirty() {
  return Object.keys(extEdits).length > 0;
}

function dropExtEdits() {
  extEdits = {};
  if (extSavingEdits !== null) extSavingEdits = {};
}

function reconcileExtEdits() {
  for (const [name, value] of Object.entries(extEdits)) setExtEdit(name, value, false);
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
  const here = new Set(exts.map((x) => x.name));
  const toggle = (x) => {
    const box = el("input", { type: "checkbox", name: x.name, disabled });
    box.checked = extOn(x.name);
    // 필요한 확장이 꺼져 있으면 켤 수 없고, 다른 확장이 필요로 하는 확장을 끄면 함께 꺼진다고 묻는다
    box.addEventListener("change", () => onExtensionToggle(box, x, list, groupKey));
    return box;
  };
  // 애드온은 딸린 확장의 칸 안에 체크 칸과 이름만 둔다(그 확장이 이 목록에 없으면 보통 칸으로 보인다)
  const items = exts.filter((x) => !here.has(x.addon_of)).map((x) => {
    const needs = x.requires.length ? `필요한 확장: ${x.requires.map((n) => {
      const dep = list.find((item) => item.name === n);
      return dep ? extensionLocationLabel(dep, groupKey) : (titles[n] || n);
    }).join(", ")}` : "";
    const reqPlatforms = groupKey === "common" && (x.requires_platforms || []).length
      ? `필요한 플랫폼: ${x.requires_platforms.join(", ")}` : ""; //
    return el("div", { class: "ext-row", dataset: { ext: x.name } },
      el("label", { class: "check" }, toggle(x), `${x.title} ${x.version}`),
      el("p", { class: "muted ext-desc", text: [x.description, needs, reqPlatforms].filter(Boolean).join(" ") }),
      ...exts.filter((y) => y.addon_of === x.name).map((y) =>
        el("div", { class: "ext-row ext-addon", dataset: { ext: y.name } }, el("label", { class: "check" }, toggle(y), y.title))));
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
    const missing = ext.requires.filter((n) => !extOn(n));
    if (missing.length) {
      box.checked = extOn(ext.name);
      toast(`${ext.title} 확장은 ${missing.map(ref).join(", ")} 확장이 켜져 있어야 켤 수 있습니다`, true);
      return;
    }
    setExtEdit(ext.name, true);
    return;
  }
  const dependents = [];
  const todo = [ext.name];
  while (todo.length) {
    const cur = todo.pop();
    for (const x of list) {
      if (x.requires.includes(cur) && extOn(x.name) && !dependents.includes(x.name)) {
        dependents.push(x.name);
        todo.push(x.name);
      }
    }
  }
  if (!dependents.length) {
    setExtEdit(ext.name, false);
    return;
  }
  const ok = await inlineConfirm(box.closest(".ext-row") || box.closest("label"),
    `${ext.title} 확장을 끄면 ${dependents.map(ref).join(", ")} 확장도 함께 꺼집니다. 끌까요?`,
    "함께 끄기", { danger: true, trigger: box });
  if (!ok) {
    box.checked = extOn(ext.name);
    return;
  }
  setExtEdit(ext.name, false);
  for (const name of dependents) {
    setExtEdit(name, false);
    const depBox = extensionBox(name);
    if (depBox) depBox.checked = false;
  }
}

async function saveExtensions(event) {
  event.preventDefault();
  const submit = event.submitter || event.target.querySelector("button[type=submit]");
  const ok = await inlineConfirm(submit.closest(".form-actions") || submit,
    "확장을 켜거나 끈 것은 서버를 다시 시작해야 적용됩니다. 지금은 설정만 저장하고, 다음에 서버가 시작될 때 반영됩니다. 저장할까요?",
    "저장", { trigger: submit });
  if (!ok) return;
  if (extSavingEdits !== null) {
    toast("앞의 저장이 끝난 뒤 다시 저장하십시오", true);
    return;
  }
  const changes = { ...extEdits };
  extSavingEdits = {};
  let info, laterEdits;
  try {
    info = await act(() => api("PATCH", "/api/extensions", { changes }), "확장 설정을 저장했습니다. 서버를 다시 시작하면 적용됩니다");
    laterEdits = extSavingEdits;
  } finally {
    extSavingEdits = null;
  }
  if (info) {
    settingsReadOrder.invalidate("extensions");
    extensionsInfo = info;
    for (const [name, value] of Object.entries(laterEdits)) extEdits[name] = value;
    reconcileExtEdits();
    renderGeneralPanels();
  } else {
    await refreshPlatformsAndTools();
  }
}

registerSettingsPart("general", {
  extraDirty: extDirty,
  extraDiscard() {
    dropExtEdits();
    if (generalPart !== "main") renderGeneralPanels();
  },
  bind() {
    for (const name of STATIC_GENERAL_PARTS) {
      $(`gstab-${name}`).addEventListener("click", (ev) => selectGeneralPart(name, { trigger: ev.currentTarget }));
    }
    bindInnerTabKeys("general-subtabs", generalParts, () => generalPart, selectGeneralPart, "gstab");
    dropExtEdits();
    renderGeneralSubtabs();
    renderGeneralPanels();
  },
  // 설정에 들어올 때 한 번은 마지막에 읽은 값으로 다시 그린다. 저장하지 않은 감시 주기 칸은 떠날 때 묻지 않으므로
  // 남겨 두면 저장된 값처럼 보인다. 들어올 때는 열린 확인 줄이 없고, 이 뒤의 다시 읽기는 값이 달라진 칸만 그린다
  open: () => renderGeneralPanels(),
  refresh: refreshPlatformsAndTools,
  enter() { selectGeneralPart(generalPart, { push: false }); },
  hash: generalHash,
  fromHash: (sub, { force }) => applyGeneralSub(sub, { push: false, force }),
  hashChange: (sub, trigger) => applyGeneralSub(sub, { push: false, trigger }),
});
