"use strict";
// 허브의 플랫폼: 위쪽 줄의 이름 링크와 첫 화면(홈)의 상태, 최근 녹화, 다운로드 모두 멈춤,
// 전역설정 > 플랫폼의 켜기·끄기·고지 동의.
// 서버에서 온 문자열은 전부 textContent로만 넣는다.
(function () {
  const REASON_MS = 30000;   // 끌 수 없는 까닭은 플랫폼마다 이 간격보다 자주 묻지 않는다
  const NOT_APPLIED = "플랫폼이 아직 적용하지 않았습니다";
  const NOTICE_LOAD_ERROR = "고지 글을 불러오지 못했습니다. 플랫폼이 뜬 뒤 다시 시도해 주십시오";
  const NOT_REPORTED_ERROR = "이 플랫폼이 아직 허브에 연결되지 않았습니다. 플랫폼이 뜬 뒤 다시 시도해 주십시오";
  const STATE_LABELS = {
    waiting: "연결 기다림",
    ok: "연결됨",
    lost: "응답 없음",
    version: "판이 맞지 않음",
  };
  const STATE_BADGE = {
    waiting: "badge warn",
    ok: "badge ok",
    lost: "badge bad",
    version: "badge warn",
  };
  const PREFIX_RE = /^\/p\/[a-z][a-z0-9_]{0,31}$/;
  const RECENT_COUNT = 3;
  const EXTRA_MS = 60000;    // 최근 녹화와 확장 목록을 다시 묻는 간격
  const PAUSE_SUFFIX = "_paused";   // 다운로드 확장의 전체 일시정지 설정. 이렇게 끝나는 켬·끔 설정은 이것 하나다

  let dialogOpen = false;
  let busy = false;
  // 플랫폼 → { at: 마지막으로 물은 시각, text: 받은 까닭(받지 못했으면 "") }. 목록을 다시 그려도 남는다
  const reasons = new Map();
  // 열린 플랫폼 → { at: 물은 시각, connected: 연결됨이었는가, recent: 최근 녹화(null은 아직 없음), failed, key: 전체 일시정지 설정 이름(""은 다운로드 없음, undefined는 모름) }.
  // 닫힌 플랫폼은 지운다
  const extras = new Map();
  let reloadExtras = false;
  let lastList = [];
  let pausing = false;
  let loadError = "";      // 목록을 받지 못한 까닭. 다음에 받으면 지운다
  let changeError = "";    // 켜기·끄기가 실패한 까닭. 다시 누르거나 화면을 다시 열면 지운다
  let listRead = 0;
  let appliedListRead = 0;
  let paintedTabs = "";
  let paintedSwitches = "";

  function showErrors() {
    for (const [id, text] of [["hub-error", loadError], ["platform-switch-error", [changeError, loadError].filter(Boolean).join(" ")]]) {
      const box = $(id);
      if (box.textContent !== text) box.textContent = text;
      box.hidden = !text;
    }
  }

  function showChangeError(message) {
    changeError = message;
    showErrors();
  }

  function safePrefix(value) {
    const text = String(value || "");
    return PREFIX_RE.test(text) ? text : "";
  }

  // 꺼 달라고 했는데 플랫폼이 아직 일하는 행에 붙이는 안내
  function stillRunning(p) {
    return p.pending === true && p.selected === false && p.running === true;
  }

  function reasonText(id) {
    const known = reasons.get(id);
    return (known && known.text) || NOT_APPLIED;
  }

  // 플랫폼 화면이 쓰는 목록에서 자기 행의 `disable_blocked`(끌 수 없는 까닭)를 받는다. 받지 못해도 화면은 그대로다
  async function askReason(p) {
    const id = String(p.id || "");
    const prefix = safePrefix(p.prefix);
    const known = reasons.get(id);
    if (!prefix || (known && Date.now() - known.at < REASON_MS)) return;
    const entry = { at: Date.now(), text: known ? known.text : "" };
    reasons.set(id, entry);
    let text = "";
    try {
      const data = await rawApi("GET", `${prefix}/api/platforms`, undefined, { own401: true });
      const list = Array.isArray(data.platforms) ? data.platforms : [];
      const match = list.find((item) => item && item.id === id);
      text = match && match.disable_blocked ? String(match.disable_blocked) : "";
    } catch (e) { /* 받지 못하면 기본 안내를 보인다 */ }
    entry.text = text;
    for (const row of document.querySelectorAll(".hub-row, .switch-row")) {
      if (row.dataset.platform !== id) continue;
      const note = row.querySelector('[data-role="blocked"]');
      if (note) note.textContent = reasonText(id);
    }
  }

  function recentSeconds(s) {
    if (s.media_seconds) return s.media_seconds;
    const span = (Date.parse(s.ended_at) - Date.parse(s.started_at)) / 1000;
    return span > 0 ? span : 0;
  }

  function paintRecent(box, id) {
    const known = extras.get(id);
    if (known && known.failed) {
      box.replaceChildren(el("span", { class: "hub-recent-failed", text: "받지 못했습니다" }));
    } else if (!known || !known.recent) {
      box.replaceChildren();
    } else if (!known.recent.length) {
      box.replaceChildren(el("span", { class: "muted", text: "녹화가 없습니다" }));
    } else {
      box.replaceChildren(el("ul", {}, ...known.recent.map((s) => el("li", {},
        el("span", { class: "hub-recent-when num", text: formatWhen(s.started_at) }),
        el("span", { class: "hub-recent-channel", text: String(s.channel_name || "지운 채널") }),
        el("span", { class: "hub-recent-title", text: String(s.title || "제목 없음") }),
        el("span", { class: "hub-recent-len num", text: s.ended_at ? hms(recentSeconds(s)) : "녹화 중" })))));
    }
  }

  function repaintRecent(id) {
    for (const row of document.querySelectorAll(".hub-row")) {
      if (row.dataset.platform !== id) continue;
      const box = row.querySelector(".hub-recent");
      if (box) paintRecent(box, id);
    }
  }

  // 설정에서 전체 일시정지의 이름을 얻는다. 다운로드 확장이 켜진 플랫폼의 설정에만 있다. 없으면 ""
  async function askPauseKey(prefix) {
    const data = await rawApi("GET", `${prefix}/api/settings`);
    const settings = data && data.settings;
    if (!settings || typeof settings !== "object") throw new Error("설정의 꼴이 다릅니다");
    return Object.keys(settings).find((k) => k.endsWith(PAUSE_SUFFIX) && typeof settings[k] === "boolean") || "";
  }

  function fetchExtras(id, prefix, connected) {
    const known = extras.get(id);
    const entry = { at: Date.now(), connected, recent: known ? known.recent : null, failed: known ? known.failed : false,
      key: known ? known.key : undefined };
    extras.set(id, entry);
    // 답은 물은 때의 항목에만 적는다. 그 사이 다시 물었거나 플랫폼이 닫혔으면 화면이 읽지 않는 항목이라 늦은 답은 보이지 않는다
    rawApi("GET", `${prefix}/api/sessions?limit=${RECENT_COUNT}`).then((data) => {
      if (!Array.isArray(data.sessions)) throw new Error("기록의 꼴이 다릅니다");
      entry.recent = data.sessions.filter(Boolean).slice(0, RECENT_COUNT);
      entry.failed = false;
      repaintRecent(id);
    }).catch(() => {
      entry.recent = null;
      entry.failed = true;
      repaintRecent(id);
    });
    askPauseKey(prefix).then((key) => {
      entry.key = key;
      showDownloadButtons();
    }).catch(() => { /* 다음에 다시 묻는다. 앞서 안 것은 둔다 */ });
  }

  // 첫 화면이 보일 때 열린 플랫폼만 묻는다. 처음 열렸을 때, 1분이 지났을 때, 화면을 다시 열었을 때, 끊겼다가 다시 연결됐을 때다
  function syncExtras(list) {
    const asking = currentView === "platforms";
    const open = new Set();
    for (const p of list) {
      const id = String(p.id || "");
      const prefix = safePrefix(p.prefix);
      if (!prefix || p.open !== true) continue;
      open.add(id);
      if (!asking) continue;
      const known = extras.get(id);
      const connected = p.state === "ok";
      const back = known && connected && !known.connected;
      if (!known || back || reloadExtras || Date.now() - known.at >= EXTRA_MS) fetchExtras(id, prefix, connected);
      else known.connected = connected;
    }
    for (const id of [...extras.keys()]) if (!open.has(id)) extras.delete(id);
    if (asking) reloadExtras = false;
  }

  function showDownloadButtons() {
    $("hub-downloads").hidden = viewOnly || ![...extras.values()].some((entry) => entry.key);
  }

  function showResults(results) {
    const box = $("hub-download-result");
    box.replaceChildren(...results.map((r) => el("li", { class: r.ok ? "" : "bad", text: r.text })));
    box.hidden = !results.length;
  }

  async function setDownloads(paused) {
    if (pausing) return;
    cancelInlineConfirm();
    if (!paused) {
      const agreed = await inlineConfirm(document.querySelector("#view-platforms .hub-head"),
        "플랫폼에서 따로 멈춰 둔 다운로드도 함께 이어집니다. 하나씩 멈춘 작업은 그대로 둡니다.",
        "모두 이어서", { trigger: $("hub-resume-all") });
      if (!agreed || pausing) return;
    }
    pausing = true;
    const buttons = [$("hub-pause-all"), $("hub-resume-all")];
    for (const button of buttons) button.disabled = true;
    const results = [];
    showResults(results);
    try {
      let list = lastList;
      try {
        const data = await rawApi("GET", lrHub("/api/platforms"));
        if (Array.isArray(data.platforms)) list = data.platforms;
      } catch (e) {
        if (e.status === 401) return;
      }
      for (const p of list) {
        const id = String(p.id || "");
        const prefix = safePrefix(p.prefix);
        if (!prefix || p.open !== true) continue;
        const name = String(p.name || id);
        const fail = (e) => results.push({ ok: false, text: `${name}: 실패했습니다 (${requestError(e)})` });
        let key = extras.has(id) ? extras.get(id).key : undefined;
        try {
          key = await askPauseKey(prefix);
        } catch (e) {
          if (e.status === 401) return;
          if (key === undefined) { fail(e); showResults(results); continue; }
        }
        if (!key) continue;
        try {
          await rawApi("PATCH", `${prefix}/api/settings`, { [key]: paused });
          results.push({ ok: true, text: `${name}: ${paused ? "멈췄습니다" : "이어서 받습니다"}` });
        } catch (e) {
          if (e.status === 401) return;
          fail(e);
        }
        showResults(results);
      }
    } finally {
      pausing = false;
      for (const button of buttons) button.disabled = false;
    }
  }

  // 위쪽 줄에 열린 플랫폼을 이름으로 건다. 바뀐 때만 다시 그린다
  function renderTabs(list) {
    const open = list.filter((p) => p.open === true && safePrefix(p.prefix))
      .map((p) => ({ href: `${safePrefix(p.prefix)}/`, text: String(p.name || p.id || "") }));
    const wanted = JSON.stringify(open);
    if (wanted === paintedTabs) return;
    paintedTabs = wanted;
    $("platform-tabs").replaceChildren(...open.map((p) => el("a", { class: "tab-link platform-tab", href: p.href, text: p.text })));
    scrollTabIntoView(document.querySelector('.tab[aria-selected="true"]'));
  }

  function rowHead(p) {
    const state = String(p.state || "waiting");
    const selected = Boolean(p.selected);
    return el("div", { class: "hub-row-main" },
      el("strong", { class: "hub-row-name", text: String(p.name || p.id || "") }),
      el("div", { class: "hub-row-badges" },
        el("span", { class: STATE_BADGE[state] || "badge", dataset: { role: "state" }, text: STATE_LABELS[state] || state }),
        el("span", { class: selected ? "badge ok" : "badge", dataset: { role: "selected" }, text: selected ? "켜짐" : "꺼짐" }),
        p.pending === true ? el("span", { class: "badge warn", dataset: { role: "pending" }, text: "적용 대기" }) : null));
  }

  function blockedNote(p) {
    return stillRunning(p)
      ? el("p", { class: "hub-row-note", dataset: { role: "blocked" }, text: reasonText(String(p.id || "")) })
      : null;
  }

  // 전역설정 > 플랫폼. 바뀐 때만 다시 그려 누르려던 단추의 초점을 잃지 않게 한다
  function renderSwitches(list) {
    // 끌 수 없는 까닭이 늦게 도착하면 askReason이 그 안내만 고친다
    const wanted = JSON.stringify(list);
    if (wanted === paintedSwitches) return;
    paintedSwitches = wanted;
    const host = $("platform-switches");
    if (!list.length) {
      host.replaceChildren(el("div", { class: "empty", text: "연결된 플랫폼이 없습니다." }));
      return;
    }
    host.replaceChildren(...list.map((p) => {
      const selected = Boolean(p.selected);
      const label = selected ? "끄기" : "켜기";
      const toggle = el("button", {
        class: selected ? "btn small" : "btn small primary", type: "button", text: label,
        "aria-label": `${String(p.name || p.id || "")} ${label}`,
      });
      toggle.addEventListener("click", () => changePlatform(p, toggle, !selected));
      return el("div", { class: "switch-row", dataset: { platform: String(p.id || "") } },
        rowHead(p), el("div", { class: "hub-row-actions" }, toggle), blockedNote(p));
    }));
  }

  function renderPlatforms(list) {
    lastList = list;
    renderTabs(list);
    if (!viewOnly) renderSwitches(list);
    renderHome(list);
    if (viewOnly) return; // 보기 전용은 기본 안내만 보인다
    for (const p of list) {
      if (stillRunning(p)) askReason(p);
      else {
        // 대기가 풀렸다: 받은 까닭은 버리고 물은 시각만 남긴다(간격 제한은 이어진다)
        const known = reasons.get(String(p.id || ""));
        if (known) known.text = "";
      }
    }
  }

  function renderHome(list) {
    const host = $("hub-list");
    $("hub-none").hidden = viewOnly || !list.length || list.some((p) => p.selected);
    if (!viewOnly) {
      syncExtras(list);
      showDownloadButtons();
    }
    if (!list.length) {
      host.replaceChildren(el("div", { class: "empty", text: "연결된 플랫폼이 없습니다." }));
      return;
    }
    const rows = list.map((p) => {
      const id = String(p.id || "");
      const prefix = safePrefix(p.prefix);
      const actions = el("div", { class: "hub-row-actions" });
      if (prefix && p.open === true) {
        actions.append(el("a", { class: "btn small", href: `${prefix}/`, text: "열기" }));
        if (!viewOnly) actions.append(el("a", { class: "btn small", href: `${prefix}/#history`, text: "기록" }));
      } else if (!viewOnly && !p.selected) {
        actions.append(el("a", { class: "btn small", href: "#settings/platforms", text: "전역설정에서 켜기" }));
      }

      let recent = null;
      if (!viewOnly && extras.has(id)) {
        recent = el("div", { class: "hub-recent", dataset: { role: "recent" } });
        paintRecent(recent, id);
      }

      return el("div", { class: "hub-row", dataset: { platform: id, state: String(p.state || "waiting") } },
        rowHead(p), actions, blockedNote(p), recent);
    });
    host.replaceChildren(...rows);
  }

  async function loadPlatforms() {
    const reading = ++listRead;
    let data;
    let error = "";
    try {
      data = await rawApi("GET", lrHub("/api/platforms"), undefined, { own401: true });
    } catch (e) {
      if (e.status === 401) {
        goLogin();
        return;
      }
      error = requestError(e, "목록을 불러오지 못했습니다.");
    }
    // 먼저 시작한 갱신이 켜기·끄기 뒤에 받은 목록을 덮지 않게 한다
    if (reading < appliedListRead) return;
    appliedListRead = reading;
    loadError = error;
    showErrors();
    if (!data) return;
    renderPlatforms(Array.isArray(data.platforms) ? data.platforms : []);
    $("hub-refreshed").textContent = `${formatWhen(Date.now(), { date: false, seconds: true })} 갱신`;
  }

  async function fetchPlatformNotice(p) {
    const prefix = safePrefix(p.prefix);
    if (!prefix) return null;
    try {
      const data = await rawApi("GET", `${prefix}/api/platforms`);
      const list = Array.isArray(data.platforms) ? data.platforms : [];
      const match = list.find((item) => item && item.id === p.id);
      const notice = match && match.notice;
      return notice && Array.isArray(notice.lines) && notice.lines.length ? notice : null;
    } catch (e) {
      if (e.status === 401) throw e;
      return null;
    }
  }

  function requestError(e, fallback = "요청에 실패했습니다.") {
    if (!e.status) return "서버에 연결하지 못했습니다.";
    return e.data.error || e.data.detail || fallback;
  }

  function openConsentDialog(p, notice) {
    const prev = document.querySelector("dialog.notice-dialog");
    if (prev) prev.remove();
    const id = String(p.id || "");
    const name = String(p.name || id);
    const dialog = el("dialog", { class: "notice-dialog", "aria-label": notice.title || name });
    const agree = el("button", { class: "btn primary", type: "button", text: notice.agree_label || "동의하고 켜기" });
    const cancel = el("button", { class: "btn", type: "button", text: "취소" });
    const errBox = el("p", { class: "form-error", role: "alert", hidden: true });

    cancel.addEventListener("click", () => dialog.close());
    agree.addEventListener("click", async () => {
      agree.disabled = true;
      errBox.hidden = true;
      try {
        await rawApi("POST", lrHub(`/api/platforms/${encodeURIComponent(id)}/enable`), { agree: true });
        dialog.close();
        showChangeError("");
        toast(`${name}을(를) 켰습니다.`);
        await loadPlatforms();
      } catch (e) {
        if (e.status === 401) { dialog.close(); return; }
        errBox.textContent = requestError(e);
        errBox.hidden = false;
        agree.disabled = false;
      }
    });

    dialog.append(
      el("h2", { text: notice.title || name }),
      el("ul", {}, ...notice.lines.map((line) => el("li", { text: String(line) }))),
      errBox,
      el("div", { class: "row end" }, cancel, agree),
    );
    dialog.addEventListener("close", () => {
      dialogOpen = false;
      dialog.remove();
    });
    dialogOpen = true;
    document.body.append(dialog);
    dialog.showModal();
  }

  async function changePlatform(p, btn, selected) {
    if (busy) return;
    busy = true;
    btn.disabled = true;
    showChangeError("");
    const id = encodeURIComponent(String(p.id || ""));
    const name = String(p.name || p.id || "");
    try {
      if (selected) {
        try {
          await rawApi("POST", lrHub(`/api/platforms/${id}/enable`), {});
        } catch (e) {
          if (e.status !== 409 || e.data.code !== "consent_required") throw e;
          const notice = await fetchPlatformNotice(p);
          if (notice) openConsentDialog(p, notice);
          else {
            showChangeError(NOTICE_LOAD_ERROR);
            toast(NOTICE_LOAD_ERROR, true);
          }
          return;
        }
      } else {
        await rawApi("POST", lrHub(`/api/platforms/${id}/disable`));
      }
      toast(selected ? `${name}을(를) 켰습니다.` : `${name} 끄기를 요청했습니다.`);
      await loadPlatforms();
    } catch (e) {
      if (e.status === 401) return;
      const fallback = e.status === 409 && e.data.code === "not_reported" ? NOT_REPORTED_ERROR : undefined;
      const message = requestError(e, fallback);
      showChangeError(message);
      toast(message, true);
    } finally {
      busy = false;
      if (btn.isConnected) btn.disabled = false;
    }
  }

  // 화면을 열 때는 최근 녹화를 새로 묻고 앞서 보인 멈춤 결과는 지운다
  async function openScreen() {
    reloadExtras = true;
    if (!pausing) showResults([]);
    await loadPlatforms();
  }

  function openSwitches() {
    showChangeError("");
    poll();
  }

  function bind() {
    // 설정 틀(settings.js)은 이 파일 뒤에 불러오므로 시작할 때 탭을 넣는다
    registerSettingsPart("platforms", { enter: openSwitches });
    // 다른 화면을 바로 열어도 위쪽 줄에 플랫폼이 나온다(첫 화면은 스스로 읽는다)
    const first = location.hash.slice(1).split("/")[0];
    if (first !== "platforms" && VIEWS[first]) poll();
    $("hub-pause-all").addEventListener("click", () => setDownloads(true));
    $("hub-resume-all").addEventListener("click", () => setDownloads(false));
  }

  async function poll() {
    if (dialogOpen || busy) return;
    try {
      await loadPlatforms();
    } catch (e) { /* 일시적인 연결 실패는 다음 주기에 다시 시도한다 */ }
  }

  registerRoleBoot("hub", { firstView: "platforms", viewOnlyTabs: ["platforms"], waitForFirstLoad: true });
  registerView("platforms", { load: openScreen, bind });
  registerBackground(poll, { viewOnly: true }); // 위쪽 줄은 어느 화면에서나 지금 상태를 따른다
})();
