"use strict";
// 설정 화면의 허브 몫: 알림, 계정·보안(로그인, 비밀번호, 접근 키), 파일 관리자. 틀은 settings.js다.
// settings-platform.js의 함수를 부르지 않는다.

// ---- 알림 ----
let settingsEvents = [];

registerSettingsPart("notify", {
  form: "settings-notify-form",
  values(f) {
    const out = { notify_enabled: f.notify_enabled.checked, notify_dedupe_seconds: Number(f.notify_dedupe_seconds.value) };
    for (const box of $("event-list").querySelectorAll("input[type=checkbox]")) out[box.name] = box.checked;
    return out;
  },
  fill(f, s) {
    f.notify_enabled.checked = s.notify_enabled;
    f.notify_dedupe_seconds.value = s.notify_dedupe_seconds;
    $("event-list").replaceChildren(...settingsEvents.map((ev) => {
      const box = el("input", { type: "checkbox", name: ev.key });
      box.checked = Boolean(s[ev.key]);
      return el("label", { class: "check" }, box, ev.label, ev.required ? el("span", { class: "req", text: "필수" }) : null);
    }));
  },
  received(payload) {
    settingsEvents = payload.events;
    setBadge($("tg-token"), payload.telegram.bot_token, "설정됨", "없음");
    setBadge($("tg-chat"), payload.telegram.chat_id, "설정됨", "없음");
  },
  extraDirty: () => secretFormDirty("telegram-form"),
  extraDiscard: () => $("telegram-form").reset(),
  bind() {
    $("telegram-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.target;
      const body = {};
      for (const key of ["bot_token", "chat_id"]) if (form[key].value.trim()) body[key] = form[key].value.trim();
      if (!Object.keys(body).length) { toast("바꿀 값을 입력하십시오", true); return; }
      const result = await act(() => api("PUT", "/api/notify/secret", body), "텔레그램 값을 저장했습니다");
      form.reset();
      if (result) {
        await readSettings();
      }
    });
    $("tg-test").addEventListener("click", async () => {
      $("tg-result").textContent = "보내는 중…";
      const result = await act(() => api("POST", "/api/notify/test"));
      $("tg-result").textContent = result ? (result.ok ? "테스트 알림을 보냈습니다" : `실패: ${result.detail}`) : "";
    });
  },
});

// ---- 파일 관리자(허브에서는 자기 탭, 역할 없는 실행에서는 일반 탭의 폼에 있다) ----
const FILE_SETTINGS = {
  values: (f) => ({
    fm_enabled: f.fm_enabled.checked,
    fm_readonly: f.fm_readonly.checked,
    fm_trash: f.fm_trash.checked,
    fm_show_hidden: f.fm_show_hidden.checked,
    dotdir_quarantine_enabled: f.dotdir_quarantine_enabled.checked,
    fm_zip_max_gib: Number(f.fm_zip_max_gib.value),
    fm_roots: lines(f.fm_roots.value),
  }),
  fill(f, s) {
    for (const key of ["fm_enabled", "fm_readonly", "fm_trash", "fm_show_hidden"]) f[key].checked = s[key];
    f.dotdir_quarantine_enabled.checked = s.dotdir_quarantine_enabled !== false;
    f.fm_zip_max_gib.value = s.fm_zip_max_gib ?? 100;
    f.fm_roots.value = s.fm_roots.join("\n");
  },
};
if (document.body.dataset.role === "hub") registerSettingsPart("files", { form: "settings-files-form", ...FILE_SETTINGS });
else addSettingsFields("general", FILE_SETTINGS);

// ---- 계정·보안 ----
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
  return accountPart === "main" ? "account" : `account/${accountPart}`;
}

function mainAccountDirty() {
  return settingsFormDirty("account");
}

function passwordFormDirty() {
  return secretFormDirty("password-form");
}

function accountSubDirty(part, nextPart) {
  if (part === nextPart) return false;
  if (part === "main") return mainAccountDirty();
  if (part === "password") return passwordFormDirty();
  return false;
}

function discardAccountSub(part) {
  if (part === "main") discardSettingsForm("account");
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
    history.pushState(null, "", location.pathname + settingsHash());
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
    history.replaceState(null, "", location.pathname + settingsHash());
  }
  return ok;
}

// ---- 접근 키 ----
const APIKEY_CONFIRM = {
  archive: "이 키로 아카이브 후보를 조회하고 원본을 지우고 알림을 보낼 수 있습니다. 발급할까요?",
  view: "이 키를 가진 프로그램은 화면 없이 채널 상태·기록·다운로드 작업·파일 목록을 읽고 녹화 파일을 내려받을 수 있습니다. 발급할까요?",
  operate: "이 키를 가진 프로그램은 화면 없이 녹화를 시작·중지하고 채널을 더하거나 지울 수 있습니다. 다운로드 작업도 더하고 취소할 수 있습니다. 발급할까요?",
};

let apiKeysDrawn = ""; // 지금 화면의 접근 키 표를 그린 값

async function loadApiKeys() {
  const apply = settingsReadOrder.start("keys");
  const info = await rawApi("GET", lrHub("/api/keys")).catch(() => null);
  if (!info || !apply()) return;
  const enabled = Boolean(info.enabled);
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
  // 값이 그대로면 표를 다시 그리지 않는다. display는 시각 글 모양이고 offered는 줄에 권한 단추를 둘지 가른다
  const scope = $("apikeys-form").elements.namedItem("scope");
  syncChatKey(info.extras);
  const boxes = () => CHAT_GRANTS.map((g) => $("apikeys-form").querySelector("#" + g.box)).filter(Boolean);
  if (info.scopes?.archive && !scope.querySelector('option[value="archive"]')) {
    scope.add(new Option(info.scopes.archive, "archive"));
    scope.addEventListener("change", () => {
      for (const box of boxes()) { // 허브에서는 나중에 생기거나 없어진다
        box.disabled = scope.value === "archive";
        if (box.disabled) box.checked = false;
      }
    });
  }
  for (const box of boxes()) box.disabled = scope.value === "archive";
  const offered = boxes().map((box) => box.id);
  const drawing = JSON.stringify([info.keys, offered, display]);
  if (drawing !== apiKeysDrawn) {
    apiKeysDrawn = drawing;
    drawApiKeyRows(info.keys, offered);
  }
  $("apikeys-form").querySelector("button[type=submit]").disabled = info.keys.length >= info.max;
  $("apikeys-result").textContent = info.keys.length >= info.max ? `키는 ${info.max}개까지 만들 수 있습니다.` : "";
}

// 채팅 확장의 키 권한. 읽기와 원본 내보내기는 따로 준다. box는 발급 폼의 체크 칸이며 확장이 켜져 있을 때만 있다
const CHAT_GRANTS = [
  { extra: "chat_read", box: "chat-key", name: "채팅 읽기", label: "채팅 읽기 (조회·MCP)",
    gives: "채팅 기록과 닉네임을 조회할 수 있습니다.", ends: "채팅 조회가 즉시 차단됩니다." },
  { extra: "chat_export", box: "chat-export-key", name: "채팅 원본 내보내기", label: "채팅 원본 내보내기 (아카이브용, 원문 ID 포함)",
    gives: "사용자 식별값 원문과 후원 정보가 포함된 채팅 원본 사본을 받을 수 있습니다.", ends: "채팅 원본 내려받기가 즉시 차단됩니다." },
];

// 허브에는 채팅 확장의 스크립트가 없다. 그 권한을 줄 수 있는 플랫폼이 연결돼 있을 때 허용 칸을 스스로 둔다
function syncChatKey(extras) {
  if (document.body.dataset.role !== "hub") return;
  const form = $("apikeys-form");
  for (const grant of CHAT_GRANTS) {
    const box = form.querySelector("#" + grant.box);
    const offered = (extras || []).includes(grant.extra);
    if (offered && !box) {
      form.querySelector(".form-actions").before(el("label", { class: "check" },
        el("input", { type: "checkbox", id: grant.box }), " " + grant.label));
    } else if (!offered && box) box.closest("label").remove();
  }
}

function drawApiKeyRows(keys, offered) {
  const when = (v) => (v ? formatWhen(v) : "");
  $("apikeys-table").tBodies[0].replaceChildren(...keys.map((k) => {
    const tr = el("tr", {},
      el("td", { text: k.name }), el("td", { text: k.scope_label + CHAT_GRANTS.filter((g) => k[g.extra]).map((g) => " · " + g.name).join("") }), el("td", {}, el("code", { text: k.prefix })),
      el("td", { text: when(k.created_at) }), el("td", { text: k.expires_at ? when(k.expires_at) + (k.expired ? " (만료됨)" : "") : "없음" }),
      el("td", { text: k.last_used_at ? `${when(k.last_used_at)} (${k.uses}번)` : "쓴 적 없음" }));
    const revBtn = el("button", { class: "btn danger", type: "button", text: "폐기", onclick: () => revokeApiKey(k, revBtn, tr) });
    const actions = el("td", {}, revBtn);
    const grants = k.expired || k.scope === "archive" ? [] : CHAT_GRANTS.filter((g) => offered.includes(g.box) || k[g.extra]);
    actions.prepend(...grants.map((g) => {
      const label = g.name + (k[g.extra] ? " 회수" : " 허용");
      const toggle = el("button", { class: "btn", type: "button", text: label, onclick: async () => {
        const note = k[g.extra] ? "이 키의 " + g.ends : "이 키를 가진 프로그램이 " + g.gives;
        if (!(await inlineConfirm(tr, `접근 키 "${k.name}"의 권한을 바꿀까요? ${note}`, label, { trigger: toggle }))) return;
        const change = async () => {
          if (g.extra === "chat_read") return { chat_read: !k.chat_read };
          // 목록을 통째로 보내므로 다른 화면에서 회수한 권한을 되살리지 않게 지금 값을 다시 읽는다
          const now = (await rawApi("GET", lrHub("/api/keys"))).keys.find((x) => x.id === k.id) || k;
          return { extras: now.extras.filter((x) => x !== g.extra).concat(k[g.extra] ? [] : [g.extra]) };
        };
        if (await act(async () => rawApi("PUT", lrHub(`/api/keys/${encodeURIComponent(k.id)}`), await change()), label)) loadApiKeys();
      } });
      return toggle;
    }));
    tr.append(actions);
    return tr;
  }));
}

async function issueApiKey(event) {
  event.preventDefault();
  const form = event.target;
  const body = { name: form.name.value.trim(), scope: form.scope.value, expiry: form.expiry.value };
  const grants = CHAT_GRANTS.filter((g) => form.querySelector("#" + g.box)?.checked);
  if (grants.length) body.extras = grants.map((g) => g.extra);
  const btn = form.querySelector("button[type=submit]");
  if (!(await inlineConfirm(form.querySelector(".form-actions") || form, APIKEY_CONFIRM[body.scope] + grants.map((g) => " " + g.gives).join(""), "발급", { trigger: btn }))) return;
  const res = await act(() => rawApi("POST", lrHub("/api/keys"), body), "접근 키를 발급했습니다");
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
  if (await act(() => rawApi("DELETE", lrHub(`/api/keys/${encodeURIComponent(k.id)}`)), "접근 키를 폐기했습니다")) loadApiKeys();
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

registerSettingsPart("account", {
  form: "settings-account-form",
  values: (f) => ({
    session_minutes: Number(f.session_minutes.value),
    login_limit_enabled: f.login_limit_enabled.checked,
    trusted_proxies: lines(f.trusted_proxies.value),
  }),
  fill(f, s) {
    f.session_minutes.value = s.session_minutes;
    f.login_limit_enabled.checked = s.login_limit_enabled;
    f.trusted_proxies.value = s.trusted_proxies.join("\n");
  },
  extraDirty: passwordFormDirty,
  extraDiscard: () => $("password-form").reset(),
  bind() {
    for (const name of ACCOUNT_PARTS) {
      $(`astab-${name}`).addEventListener("click", (ev) => selectAccountPart(name, { trigger: ev.currentTarget }));
    }
    bindInnerTabKeys("account-subtabs", visibleAccountParts, () => accountPart, selectAccountPart, "astab");
    $("password-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.target;
      if (form.new.value !== form.confirm.value) { toast("새 비밀번호가 서로 다릅니다", true); return; }
      holdLogin(); // 바꾸는 순간 세션이 끊긴다. 안내를 보여 줄 때까지 다른 조회의 401로 넘어가지 않는다
      const res = await act(() => rawApi("POST", lrHub("/api/account/password"), { current: form.current.value, new: form.new.value,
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
  },
  load: loadApiKeys,
  enter() {
    selectAccountPart(accountPart, { push: false, force: true });
    if (apiKeysEnabled !== null) loadApiKeys();
  },
  hash: accountHash,
  fromHash: (sub, { force }) => applyAccountSub(sub, { push: false, force }),
  hashChange: (sub, trigger) => applyAccountSub(sub, { push: false, trigger }),
});
