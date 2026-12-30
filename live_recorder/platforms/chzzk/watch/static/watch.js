"use strict";
// 시청 확장 화면. 시청 탭과 설정 > 시청. 서버가 준 글은 textContent로만 넣는다(el의 text).
// 전역 이름을 늘리지 않게 한 함수 안에 둔다. 화면 조각이 없으면(확장을 끈 서버) 아무것도 하지 않는다.
(function watchScreen() {
  if (!$("view-watch") && !$("spanel-watch")) return;

  const SVG = "http://www.w3.org/2000/svg";
  const VIEW_EVERY_MS = 60000;
  const BADGE_EVERY = 6; // 다른 화면에서는 6번째 주기(30초)마다 상태를 읽어 배지를 고친다
  const PAGE_SIZE = 50;
  const WATCH_PARTS = ["now", "gain", "log", "act"];
  const WATCH_SET_PARTS = ["login", "channels", "mode", "notify"];
  let state = null;
  let lastView = 0;
  let bgCount = 0;
  let watchPart = "now";
  let watchSetPart = "login";
  let lastBalanceTotal = null;
  let latestGainRows = [];
  let gainPage = { page: 0, nextCursor: null, more: false, total: 0 };
  let logPage = { page: 0, nextCursor: null, more: false, total: 0 };
  let cfg = null; // GET /api/watch/config
  let filled = {}; // 마지막으로 채운 칸의 값(처음에는 폼의 기본값)
  let configReading = null;
  let configSaving = false;
  let savedRev = null;

  const txt = (v) => (v === null || v === undefined || v === "" ? "-" : String(v));
  const when = (v) => (v ? formatWhen(v) : "-");
  const line = (label, value) => el("div", { class: "watch-kv" }, el("span", { class: "muted", text: label }), el("span", { text: txt(value) }));
  // 조건부로 빠진 칸(null·undefined·false)은 넣지 않는다. replaceChildren은 null을 글자 "null"로 넣는다
  const fill = (id, nodes) => { const box = $(id); if (box) box.replaceChildren(...nodes.filter((n) => n != null && n !== false)); };

  function watchHash() {
    return watchPart === "now" ? "#watch" : `#watch/${watchPart}`;
  }

  function selectWatchPart(part, opts) {
    const { focus = false, push = true } = opts || {};
    if (!WATCH_PARTS.includes(part)) part = "now";
    const changed = part !== watchPart;
    watchPart = part;
    for (const name of WATCH_PARTS) {
      const tab = $(`watch-stab-${name}`);
      if (tab) {
        tab.setAttribute("aria-selected", String(name === part));
        tab.setAttribute("tabindex", name === part ? "0" : "-1");
      }
      const panel = $(`watch-spanel-${name}`);
      if (panel) panel.hidden = name !== part;
    }
    if (typeof currentView !== "undefined" && currentView === "watch"
        && typeof history !== "undefined" && typeof location !== "undefined") {
      const target = location.pathname + watchHash();
      if (push && changed && history.pushState) history.pushState(null, "", target);
      else if (!push && history.replaceState) history.replaceState(null, "", target);
    }
    if (focus) {
      const tab = $(`watch-stab-${part}`);
      if (tab && tab.focus) tab.focus();
    }
  }

  // ---- 상태 ----
  async function loadState() {
    const s = await api("GET", "/api/watch/state").catch(() => null);
    if (!s) return null;
    state = s;
    showBadge(s);
    if (currentView === "watch") showState(s);
    if (currentView === "settings") showSettingsState(s);
    return s;
  }

  function badgeOf(s) {
    const link = (s && s.link && s.link.state) || "";
    if (["stale", "mismatch", "bad", "no_root", "broken"].includes(link) || (s.status && s.status.login_block)) return "!";
    if (s.rest) return "쉼";
    return "";
  }

  function showBadge(s) {
    const badge = $("watch-badge");
    if (!badge) return;
    const b = badgeOf(s);
    badge.textContent = b;
    badge.hidden = !b;
  }

  function showState(s) {
    const link = s.link || {};
    $("watch-state").textContent = link.text || "";
    const rest = s.rest;
    $("watch-rest-clear").hidden = !rest;
    $("watch-rest-banner").hidden = !rest;
    if (rest) {
      $("watch-rest-text").textContent = `쉬는 중입니다. ${rest.until_text || ""}`;
      const released = rest.released;
      $("watch-rest-chrome").textContent = released === true ? "시청기가 비켰습니다(Chrome을 닫았습니다)"
        : released === false ? "시청기가 6분 안에 비키지 않았습니다. 작업기 상태를 확인해 주세요" : "시청기가 비키는 중입니다";
      $("watch-rest-error").textContent = rest.hold_error_text || "";
    }
    const alerts = s.alerts || [];
    $("watch-alert").hidden = !alerts.length;
    $("watch-alert").replaceChildren(...alerts.map((a) => el("div", { text: a })));
    const rec = s.recording_n || 0;
    $("watch-recording").hidden = !rec;
    $("watch-recording").textContent = rec ? `녹화 중인 채널: ${rec}개(시청은 그대로 합니다)` : "";
    showStrip(s);
    showCommands(s);
    $("watch-dev").hidden = !s.dev;
  }

  function showStrip(s) {
    const st = s.status;
    if (!st) {
      $("watch-now-name").textContent = "작업기 소식이 없습니다";
      $("watch-now-sub").textContent = "";
      $("watch-state-big").textContent = "-";
      $("watch-state-big").className = "watch-strip-big";
      $("watch-state-sub").textContent = "";
      $("watch-hour-big").textContent = "-";
      $("watch-hour-slots").hidden = true;
      $("watch-hour-slots").replaceChildren();
      $("watch-hour-sub").textContent = "";
      $("watch-today-big").textContent = "-";
      $("watch-today-sub").textContent = lastBalanceTotal != null ? `잔액 합계 ${comma(lastBalanceTotal)}` : "";
      $("watch-worker-line").textContent = s.worker && s.worker.worker ? `작업기 ${s.worker.worker}` : "작업기 소식이 없습니다";
      return;
    }
    const q = st.quality || {};
    const quality = q.test ? "144p" : (q.height ? `${q.height}p` : null);
    $("watch-now-name").textContent = st.current_name || "보는 채널이 없습니다";
    const nowParts = [
      st.live && st.live.status === "OPEN" ? "방송 중" : null,
      st.live && st.live.viewers != null ? `시청자 ${comma(st.live.viewers)}` : null,
      quality,
      st.session_minutes != null ? `${Math.round(st.session_minutes)}분째` : null,
      st.pin ? `고정 ${channelName(st.pin)}` : null,
      st.ad ? "광고 대기 중(건너뛰지 않습니다)" : null,
      st.live && st.live.title ? st.live.title : null,
    ].filter(Boolean);
    $("watch-now-sub").textContent = nowParts.join(" · ");

    const acc = st.accrual || {};
    const stateBig = $("watch-state-big");
    stateBig.textContent = acc.state_text || st.state || "-";
    stateBig.className = "watch-strip-big" + (acc.state === "ok" ? " ok" : (acc.state === "suspect" || acc.state === "stalled") ? " warn" : "");
    const stateParts = [
      st.state && acc.state_text && st.state !== acc.state_text ? st.state : null,
      st.detail,
      st.since ? `${when(st.since)}부터` : null,
      acc.eligible_min != null ? `적립 가능 ${Math.round(acc.eligible_min)}분` : null,
    ].filter(Boolean);
    $("watch-state-sub").textContent = stateParts.join(" · ");

    const anchorMs = st.hour && st.hour.anchor ? Date.parse(st.hour.anchor) : NaN;
    const nowMs = Date.now();
    const slotBox = $("watch-hour-slots");
    if (!Number.isNaN(anchorMs) && nowMs >= anchorMs && st.current) {
      const slots = new Array(12).fill(0);
      for (const r of latestGainRows) {
        if (r.type !== "watch" || r.ch !== st.current || !r.ts) continue;
        const t = Date.parse(r.ts);
        if (!Number.isNaN(t) && t >= anchorMs) {
          const idx = Math.floor((t - anchorMs) / 300000);
          if (idx >= 0 && idx < 12) slots[idx] = 1;
        }
      }
      const slotNow = Math.min(11, Math.floor((nowMs - anchorMs) / 300000));
      const doneN = slots.filter(Boolean).length;
      $("watch-hour-big").textContent = `이번 시간 ${doneN} / 12칸`;
      slotBox.hidden = false;
      slotBox.setAttribute("role", "img");
      slotBox.setAttribute("aria-label", `5분 적립 ${doneN}칸`);
      slotBox.replaceChildren(...slots.map((on, i) => el("i", { class: on ? "on" : i === slotNow ? "now" : "" })));
    } else {
      $("watch-hour-big").textContent = st.hour && st.hour.eta ? `다음 ${formatWhen(st.hour.eta, { date: false })}` : "-";
      slotBox.hidden = true;
      slotBox.replaceChildren();
    }
    const hourParts = [
      st.hour && st.hour.eta ? `다음 예상 ${when(st.hour.eta)}` : null,
      st.hour && st.hour.anchor ? `기준 ${when(st.hour.anchor)}` : null,
      st.hour && st.hour.fail ? `실패 ${st.hour.fail}` : null,
    ].filter(Boolean);
    $("watch-hour-sub").textContent = hourParts.join(" · ");

    $("watch-today-big").textContent = st.today != null ? `+${comma(st.today)}` : "-";
    const todayParts = [
      st.session_minutes != null ? `세션 ${Math.round(st.session_minutes)}분` : null,
      lastBalanceTotal != null ? `잔액 합계 ${comma(lastBalanceTotal)}` : null,
    ].filter(Boolean);
    $("watch-today-sub").textContent = todayParts.join(" · ");

    const login = st.login || {};
    const cookie = s.cookie || {};
    const workerParts = [
      login.ok === true ? `로그인 유지(${when(login.at)})` : login.ok === false ? "로그인 안 됨" : null,
      cookie.present ? (cookie.expires ? `쿠키 있음(만료 ${formatWhen(cookie.expires * 1000, { time: false })})` : "쿠키 있음") : "쿠키 없음",
      s.worker && s.worker.worker ? `작업기 ${s.worker.worker}` : null,
      st.sandbox ? (st.sandbox.active === true ? "샌드박스 켜짐" : st.sandbox.active === false ? "샌드박스 꺼짐" : null) : null,
      st.chrome ? `Chrome ${st.chrome}` : null,
      st.memory_mb != null ? `메모리 ${st.memory_mb} MiB` : null,
      st.restarts != null ? `다시 띄움 ${st.restarts}회` : null,
    ].filter(Boolean);
    $("watch-worker-line").textContent = workerParts.join(" · ") || "-";
  }

  function showCommands(s) {
    const cmds = s.commands || { pending: [], recent: [] };
    const rows = cmds.pending.map((c) => el("tr", {}, el("td", { text: c.name_text }), el("td", { text: when(c.sent_at) }),
      el("td", { text: "기다리는 중" }), el("td", { text: "" })));
    for (const c of cmds.recent) {
      rows.push(el("tr", {}, el("td", { text: c.name_text }), el("td", { text: when(c.sent_at) }),
        el("td", { text: c.code_text || c.code }), el("td", { text: c.msg || "" })));
    }
    $("watch-actions-body").replaceChildren(...rows);
  }

  let channelNames = {};
  function channelName(id) {
    return channelNames[id] || (id ? id.slice(0, 8) : "");
  }

  function pinIcon() {
    if (typeof document.createElementNS !== "function") return null;
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    for (const d of [
      "M12 17v5",
      "M9 10.8a2 2 0 0 1-1.1 1.8l-1.8.9A2 2 0 0 0 5 15.2V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.8a2 2 0 0 0-1.1-1.8l-1.8-.9A2 2 0 0 1 15 10.8V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z",
    ]) {
      const path = document.createElementNS(SVG, "path");
      path.setAttribute("d", d);
      svg.append(path);
    }
    return svg;
  }

  function liveCell(live) {
    const [cls, label] = live === true ? ["on", "방송 중"] : live === false ? ["off", "꺼짐"] : ["unknown", "확인 중"];
    return el("td", {}, el("span", { class: `watch-lv ${cls}`, text: label }));
  }

  // ---- 채널·적립·기록·일일 ----
  async function loadChannels() {
    const c = await api("GET", "/api/watch/channels").catch(() => null);
    const body = $("watch-channels-body");
    if (!c || !body) return;
    for (const r of [...c.group, ...c.follows]) if (r.name) channelNames[r.id] = r.name;
    const row = (r, group) => {
      const pinned = c.pin === r.id;
      const tier = group ? (r.following ? "1순위 · 녹화 채널 · 팔로우 중" : "1순위 · 녹화 채널")
        : (c.include_followings ? "2순위 · 팔로우" : "2순위 · 팔로우(시청 후보 아님)");
      const label = pinned ? "고정 풀기" : "고정";
      return el("tr", { class: (c.current === r.id ? "watch-current" : "") + (!group && !c.include_followings ? " watch-off" : "") },
        el("td", { text: tier }),
        el("td", { text: r.name || r.id.slice(0, 8) }),
        liveCell(r.live),
        el("td", { class: "num", text: r.viewers != null ? comma(r.viewers) : "-" }),
        el("td", { class: "num", text: r.balance != null ? comma(r.balance) : "-" }),
        el("td", { class: "num", text: txt(r.rank) }),
        el("td", {}, el("button", {
          class: pinned ? "watch-pin on" : "watch-pin", type: "button",
          title: label, "aria-label": label, "aria-pressed": String(pinned),
          onclick: () => setPin(pinned ? "" : r.id),
        }, pinIcon())));
    };
    body.replaceChildren(...c.group.map((r) => row(r, true)), ...c.follows.map((r) => row(r, false)));
    $("watch-channels-note").hidden = !c.truncated;
    $("watch-channels-note").textContent = c.truncated ? "팔로우 목록이 많아 일부만 보입니다" : "";
  }

  async function setPin(id) {
    if (configSaving) return toast("앞의 저장이 끝난 뒤 다시 저장하십시오", true);
    configSaving = true;
    try {
      const r = await act(() => api("PUT", "/api/watch/config", { queue: { pin: id } }), id ? "고정했습니다" : "고정을 풀었습니다");
      if (r) {
        settingsReadOrder.invalidate("watch-config");
        if ($("spanel-watch")) fillConfig(r, configEdits());
        else cfg = r;
        loadChannels();
      }
    } finally {
      configSaving = false;
    }
  }

  function updatePager(st, rows, res, countId, prevId, latestId) {
    const total = res.total != null ? res.total : rows.length;
    st.total = total;
    st.more = Boolean(res.more);
    st.nextCursor = rows.length ? rows[rows.length - 1].id : null;
    if (!rows.length) {
      $(countId).textContent = `전체 ${comma(total)}줄`;
    } else if (st.page === 0) {
      $(countId).textContent = `최근 ${rows.length}줄 · 전체 ${comma(total)}줄`;
    } else {
      const from = st.page * PAGE_SIZE + 1;
      $(countId).textContent = `${from}~${from + rows.length - 1}번째 · 전체 ${comma(total)}줄`;
    }
    $(latestId).hidden = st.page === 0;
    $(prevId).hidden = st.page === 0 && !st.more;
    $(prevId).disabled = !st.more;
  }

  async function loadBalancesSummary() {
    const b = await api("GET", "/api/watch/balances?limit=1").catch(() => null);
    if (!b) return;
    const last = b.rows[0];
    lastBalanceTotal = last ? last.total : null;
    $("watch-balance-head").textContent = last ? `${formatWhen(last.ts, { date: false })} 기준 · 합계 ${comma(last.total)}` : "잔액 기록이 없습니다";
    fill("watch-balance-top", last ? last.top.map((t) => el("div", { class: "watch-kv" },
      el("span", { text: t.name }), el("span", { text: comma(t.amount) }))) : []);
    if (state && currentView === "watch") showStrip(state);
  }

  let gainSeq = 0;
  let dailySeq = 0;
  let logSeq = 0;

  async function loadGain(older) {
    const seq = ++gainSeq;
    const before = older && gainPage.nextCursor ? `&before_id=${gainPage.nextCursor}` : "";
    const g = await api("GET", `/api/watch/events?group=gain&limit=${PAGE_SIZE}${before}`).catch(() => null);
    if (seq !== gainSeq || !g) return;
    gainPage.page = older ? gainPage.page + 1 : 0;
    if (!older) {
      latestGainRows = g.rows;
      if (state && currentView === "watch") showStrip(state);
    }
    $("watch-gain-body").replaceChildren(...g.rows.map((r) => el("tr", {},
      el("td", { class: "num", text: when(r.ts) }),
      el("td", { text: r.ch_name || (r.ch ? r.ch.slice(0, 8) : "-") }),
      el("td", { text: r.type_text }),
      el("td", { class: "num", text: r.amount != null ? comma(r.amount) : "-" }),
      el("td", { class: "num", text: r.balance != null ? comma(r.balance) : "-" }))));
    updatePager(gainPage, g.rows, g, "watch-gain-count", "watch-gain-prev", "watch-gain-latest");
    const wrap = $("watch-gain-wrap");
    if (wrap) wrap.scrollTop = 0;
  }

  async function loadDaily(day) {
    const seq = ++dailySeq;
    const q = day ? `?day=${encodeURIComponent(day)}` : "";
    const d = await api("GET", `/api/watch/daily${q}`).catch(() => null);
    if (seq !== dailySeq || !d) return;
    const pick = $("watch-daily-day");
    pick.replaceChildren(...d.days.map((x) => el("option", { value: x, text: x, selected: x === d.day })));
    $("watch-daily-text").textContent = d.text || "일일 요약이 없습니다";
    $("watch-daily-watched").textContent = "";
  }

  async function loadLog(older) {
    const seq = ++logSeq;
    const group = $("watch-log-group").value;
    const before = older && logPage.nextCursor ? `&before_id=${logPage.nextCursor}` : "";
    const r = await api("GET", `/api/watch/events?limit=${PAGE_SIZE}${group ? `&group=${group}` : ""}${before}`).catch(() => null);
    if (seq !== logSeq || group !== $("watch-log-group").value || !r) return;
    logPage.page = older ? logPage.page + 1 : 0;
    $("watch-log-body").replaceChildren(...r.rows.map((x) => el("tr", {},
      el("td", { class: "num", text: when(x.ts) }),
      el("td", { text: x.type_text }),
      el("td", { text: x.ch_name || (x.ch ? x.ch.slice(0, 8) : "") }),
      el("td", { class: "num", text: txt(x.amount) }),
      el("td", { text: x.summary }))));
    updatePager(logPage, r.rows, r, "watch-log-count", "watch-log-prev", "watch-log-latest");
    const box = $("watch-log");
    if (box) box.scrollTop = 0;
  }

  // ---- 명령 ----
  function viewPending() {
    return Boolean(state && state.commands && state.commands.pending.some((c) => c.name === "view"));
  }

  async function sendView() {
    if (viewPending() || !state || !state.link || state.link.state !== "ok") return;
    lastView = Date.now();
    await api("POST", "/api/watch/cmd", { name: "view" }).catch(() => null);
  }

  async function sendCmd(name, extra) {
    return act(() => api("POST", "/api/watch/cmd", { name, ...(extra || {}) }), "명령을 보냈습니다");
  }

  async function waitResult(id, limitMs) {
    const end = Date.now() + limitMs;
    while (Date.now() < end) {
      await new Promise((ok) => setTimeout(ok, 2000));
      const s = await loadState();
      const hit = s && s.commands.recent.find((c) => c.id === id);
      if (hit) return hit;
    }
    return null;
  }

  async function getShot() {
    const note = $("watch-shot-note");
    const r = await sendCmd("shot");
    if (!r || !r.id) return;
    note.textContent = "작업기에서 화면을 가져오는 중입니다";
    const done = await waitResult(r.id, 130000);
    if (!done) { note.textContent = "작업기가 답하지 않았습니다"; return; }
    if (!done.ok) { note.textContent = done.msg === "no_shot" ? "가져올 화면이 없습니다" : (done.code_text || ""); return; }
    note.textContent = `마지막 ${formatWhen(Date.now(), { date: false })}`;
    const img = $("watch-shot-img");
    img.src = lrUrl(`/api/watch/shot?t=${Date.now()}`);
    img.hidden = false;
    $("watch-shot-empty").hidden = true;
  }

  // ---- 시청 탭 등록 ----
  async function loadAll() {
    await loadState();
    if (Date.now() - lastView >= VIEW_EVERY_MS || !lastView) sendView();
    loadChannels();
    loadBalancesSummary();
    loadGain(false);
    loadDaily("");
    loadLog(false);
  }

  if ($("view-watch")) {
    registerView("watch", {
      load: loadAll,
      hash: watchHash,
      fromHash(part) { watchPart = WATCH_PARTS.includes(part) ? part : "now"; },
      hashChange(part) { selectWatchPart(part, { push: false }); },
      async tick() {
        await loadState();
        if (Date.now() - lastView >= VIEW_EVERY_MS) sendView();
      },
      enter() {
        lastView = 0;
        selectWatchPart(watchPart, { push: false });
        return true;
      },
      bind() {
        for (const name of WATCH_PARTS) {
          $(`watch-stab-${name}`).addEventListener("click", () => selectWatchPart(name));
        }
        $("watch-subtabs").addEventListener("keydown", (event) => {
          const i = WATCH_PARTS.indexOf(watchPart);
          const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: WATCH_PARTS.length - 1 }[event.key];
          if (next === undefined) return;
          event.preventDefault();
          selectWatchPart(WATCH_PARTS[(next + WATCH_PARTS.length) % WATCH_PARTS.length], { focus: true });
        });
        for (const h of [1, 2, 4]) {
          $(`watch-rest-${h}`).addEventListener("click", async () => {
            if (await act(() => api("POST", "/api/watch/rest", { hours: h }), `${h}시간 쉽니다`)) loadState();
          });
        }
        $("watch-rest-clear").addEventListener("click", async () => {
          if (await act(() => api("POST", "/api/watch/rest/clear"), "쉬기를 풀었습니다")) loadState();
        });
        $("watch-refresh").addEventListener("click", () => {
          loadState(); loadChannels(); loadBalancesSummary(); loadGain(false); loadDaily($("watch-daily-day").value); loadLog(false);
        });
        $("watch-daily-day").addEventListener("change", () => loadDaily($("watch-daily-day").value));
        $("watch-gain-prev").addEventListener("click", () => loadGain(true));
        $("watch-gain-latest").addEventListener("click", () => loadGain(false));
        $("watch-log-group").addEventListener("change", () => loadLog(false));
        $("watch-log-prev").addEventListener("click", () => loadLog(true));
        $("watch-log-latest").addEventListener("click", () => loadLog(false));
        $("watch-shot-get").addEventListener("click", getShot);
        $("watch-cmd-reload").addEventListener("click", () => sendCmd("reload"));
        $("watch-cmd-restart").addEventListener("click", async (ev) => {
          const btn = ev.currentTarget;
          if (await inlineConfirm(btn.closest(".row") || btn, "Chrome을 닫고 다시 띄웁니다. 다시 띄울까요?", "다시 띄우기", { danger: true, trigger: btn })) {
            sendCmd("restart");
          }
        });
        $("watch-dev-send").addEventListener("click", () => sendCmd("test", { kind: $("watch-dev-kind").value }));
      },
    });
    registerBackground(() => {
      if (currentView === "watch") return;
      bgCount += 1;
      if (bgCount % BADGE_EVERY === 1) loadState();
    });
  }

  // ---- 설정 > 시청 ----
  const GROUPS = {
    "watch-set-channels": ["exclude_ids", "include_followings", "pin", "pin_switch"],
    "watch-set-mode": ["quality", "active_hours", "preempt", "claim_others", "volume", "paused"],
    "watch-set-notify": ["notify_hourly", "notify_hour_lost", "notify_hour_elsewhere", "notify_accrual", "daily_summary", "daily_notify"],
  };
  const FIELDS = {
    include_followings: "watch-set-include-followings", pin: "watch-set-pin", pin_switch: "watch-set-pin-switch", quality: "watch-set-quality",
    active_hours: "watch-set-active-hours", preempt: "watch-set-preempt", claim_others: "watch-set-claim-others",
    volume: "watch-set-volume", paused: "watch-set-paused", notify_hourly: "watch-set-notify-hourly",
    notify_hour_lost: "watch-set-notify-hour-lost", notify_hour_elsewhere: "watch-set-notify-hour-elsewhere",
    notify_accrual: "watch-set-notify-accrual", daily_summary: "watch-set-daily-summary", daily_notify: "watch-set-daily-notify",
  };
  let excl = new Set(); // 고치는 중인 통나무 모으기 뺀 채널(ext.exclude_ids)
  const EXT_KEYS = ["daily_notify", "exclude_ids"];

  function readField(key) {
    if (key === "exclude_ids") return [...excl].sort();
    const node = $(FIELDS[key]);
    return node.type === "checkbox" ? node.checked : node.value;
  }

  function writeField(key, value) {
    const node = $(FIELDS[key]);
    if (node.type === "checkbox") {
      node.checked = Boolean(value);
    } else {
      value = value ?? "";
      if (key === "pin" && value && !Array.from(node.options).some((option) => option.value === value)) {
        node.append(el("option", { value, text: value.slice(0, 8) }));
      }
      node.value = value;
    }
  }

  function configValues() {
    return Object.fromEntries(["exclude_ids", ...Object.keys(FIELDS)].map((key) => [key, readField(key)]));
  }

  function configEdits(base = filled) {
    return Object.entries(configValues()).filter(([key, value]) => !sameSetting(base[key], value));
  }

  function collectBox(id, label) {
    const box = el("input", { type: "checkbox", "aria-label": `${label} 통나무 모으기` });
    box.checked = !excl.has(id);
    box.addEventListener("change", () => { if (box.checked) excl.delete(id); else excl.add(id); });
    return el("label", { class: "check watch-collect" }, box, "모으기");
  }

  // 1순위(녹화 채널)와 2순위(팔로우) 목록. 이름은 textContent로만
  function showChannelList() {
    const c = cfg || { group: [], follow: { list: [] } };
    const marks = (r) => [r.recording ? "녹화 중" : null, r.auto_record ? null : "자동 녹화 꺼짐",
      r.over ? `앞 ${c.group_max}개 밖` : null, r.following ? "팔로우 중" : null].filter(Boolean).join(" · ");
    const rows = c.group.map((r) => el("div", { class: "watch-chan" + (r.auto_record && !r.over ? "" : " watch-off") },
      el("span", { class: "watch-rank", text: r.rank ? `${r.rank}` : "-" }), el("span", { class: "watch-chan-name", text: r.name || r.id.slice(0, 8) }),
      el("span", { class: "muted", text: marks(r) }), el("span", { class: "grow" }), collectBox(r.id, r.name || r.id.slice(0, 8))));
    fill("watch-set-group", rows.length ? rows : [el("div", { class: "muted", text: "치지직 녹화 채널이 없습니다" })]);
    $("watch-set-group-note").textContent = c.group.length
      ? `후보가 될 수 있는 채널 ${c.group_eligible}개 중 앞 ${Math.min(c.group_eligible, c.group_max)}개를 씁니다(최대 ${c.group_max}개).` : "";
    const f = c.follow || { list: [] };
    const frows = (f.list || []).map((x) => el("div", { class: "watch-chan" },
      el("span", { class: "watch-chan-name", text: x.name || x.id.slice(0, 8) }), el("span", { class: "muted", text: x.open ? "방송 중" : "" }),
      el("span", { class: "grow" }), collectBox(x.id, x.name || x.id.slice(0, 8))));
    fill("watch-set-follow", frows.length ? frows : [el("div", { class: "muted", text: "받은 팔로우 목록이 없습니다" })]);
    const count = f.n != null ? `${f.n}개${f.in_group ? `(1순위에 있는 ${f.in_group}개 제외)` : ""}, ` : "";
    const note = f.at ? `${count}${when(f.at)}에 받음(1시간마다·로그인이 바뀌면 다시 받습니다)`
      : "아직 받지 않았습니다(녹화기 치지직 로그인이 있으면 받습니다)";
    $("watch-set-follow-note").textContent = f.result && f.result !== "ok" ? `${note} · 마지막 시도: ${f.result}` : note;
    const pin = $("watch-set-pin");
    const now = c.queue ? c.queue.pin : "";
    const seen = new Set();
    const opts = [];
    for (const r of [...c.group, ...(f.list || [])]) {
      if (seen.has(r.id)) continue;
      seen.add(r.id);
      opts.push(el("option", { value: r.id, text: r.name || r.id.slice(0, 8), selected: r.id === now }));
    }
    pin.replaceChildren(el("option", { value: "", text: "없음" }), ...opts);
    if (now && !seen.has(now)) pin.append(el("option", { value: now, text: now.slice(0, 8), selected: true }));
  }

  function fillConfig(c, keep = []) {
    cfg = c;
    const all = { ...c.queue, ...c.ext };
    const excluded = new Set(c.ext.exclude_ids || []);
    const editedExclusions = keep.find(([key]) => key === "exclude_ids");
    excl = editedExclusions ? new Set(editedExclusions[1]) : excluded;
    showChannelList();
    for (const key of Object.keys(FIELDS)) writeField(key, all[key]);
    filled = { ...configValues(), exclude_ids: [...excluded].sort() };
    for (const [key, value] of keep) if (key !== "exclude_ids") writeField(key, value);
    $("watch-set-broken").hidden = !c.broken;
    $("watch-set-broken").textContent = c.broken_text || "";
    $("watch-set-notify-off").hidden = c.notify_enabled !== false;
    showApplied(c);
  }

  function showApplied(c) {
    const box = $("watch-set-applied");
    if (!c || c.rev == null) { box.textContent = ""; return; }
    if (c.error_text && c.applied_rev !== c.rev) box.textContent = `작업기가 설정을 받지 않았습니다(${c.error_text})`;
    else if (c.applied_rev === c.rev) box.textContent = savedRev ? "반영했습니다" : "";
    else box.textContent = "작업기에 반영하는 중입니다";
  }

  function discardConfig() {
    if (cfg) {
      fillConfig(cfg);
    } else {
      excl = new Set(filled.exclude_ids);
      for (const key of Object.keys(FIELDS)) writeField(key, filled[key]);
    }
  }

  async function loadConfig() {
    const apply = settingsReadOrder.start("watch-config");
    const pending = (async () => {
      const c = await api("GET", "/api/watch/config").catch(() => null);
      if (c && apply()) fillConfig(c, configEdits());
    })();
    configReading = pending;
    try {
      await pending;
    } finally {
      if (configReading === pending) configReading = null;
    }
    loadState();
  }

  async function saveGroup(form) {
    const result = $(`${form}-result`);
    if (configSaving) {
      result.textContent = "앞의 저장이 끝난 뒤 다시 저장하십시오";
      return;
    }
    configSaving = true;
    try {
      if (!cfg) {
        await (configReading || loadConfig());
        if (!cfg) {
          result.textContent = "시청 설정을 읽지 못했습니다. 다시 저장하십시오";
          return;
        }
      }
      const sent = configValues();
      const body = {};
      for (const key of GROUPS[form]) {
        const side = EXT_KEYS.includes(key) ? "ext" : "queue";
        (body[side] ||= {})[key] = key === "volume" ? Number(sent[key]) : sent[key];
      }
      const c = await api("PUT", "/api/watch/config", body);
      const base = { ...filled, ...Object.fromEntries(GROUPS[form].map((key) => [key, sent[key]])) };
      settingsReadOrder.invalidate("watch-config");
      savedRev = c.rev;
      fillConfig(c, configEdits(base));
      result.textContent = "저장했습니다";
    } catch (e) {
      result.textContent = e.message;
    } finally {
      configSaving = false;
    }
  }

  function watchSetHash() {
    return watchSetPart === "login" ? "watch" : `watch/${watchSetPart}`;
  }

  function selectWatchSetPart(part, opts) {
    const { focus = false, push = true } = opts || {};
    if (!WATCH_SET_PARTS.includes(part)) part = "login";
    const changed = part !== watchSetPart;
    watchSetPart = part;
    for (const name of WATCH_SET_PARTS) {
      const tab = $(`watch-set-stab-${name}`);
      if (tab) {
        tab.setAttribute("aria-selected", String(name === part));
        tab.setAttribute("tabindex", name === part ? "0" : "-1");
      }
      const panel = $(`watch-set-spanel-${name}`);
      if (panel) panel.hidden = name !== part;
    }
    if (typeof currentView !== "undefined" && currentView === "settings"
        && typeof settingsPart !== "undefined" && settingsPart === "watch"
        && typeof history !== "undefined" && typeof location !== "undefined") {
      const target = `${location.pathname}#settings/${watchSetHash()}`;
      if (push && changed && history.pushState) history.pushState(null, "", target);
      else if (!push && history.replaceState) history.replaceState(null, "", target);
    }
    if (focus) {
      const tab = $(`watch-set-stab-${part}`);
      if (tab && tab.focus) tab.focus();
    }
  }

  function showSettingsState(s) {
    if (!$("spanel-watch") || !s) return;
    const lg = s.login || {};
    fill("watch-set-login-rows", [line("녹화기 치지직 로그인", lg.present ? "있음" : "없음"), line("저장 시각", when(lg.saved_at)),
      line("작업기", lg.present ? (lg.pending ? "받기를 기다리는 중" : lg.sent && lg.worker_present ? "받음" : (lg.result_text || "넘기는 중")) : "-"),
      lg.present ? null : el("div", { class: "field-note", text: lg.text || "" })]);
    const w = s.worker || {};
    const st = s.status || {};
    fill("watch-set-worker-rows", [line("연결 상태", s.link && s.link.text), line("작업기 판", w.worker), line("시청 핵심 판", w.core),
      line("Chrome 판", w.chrome), line("샌드박스", st.sandbox ? (st.sandbox.active === true ? "켜짐" : st.sandbox.active === false ? "꺼짐" : "Chrome을 띄우기 전") : null),
      line("설정 반영 rev", st.config ? st.config.rev : null), line("거절 코드", st.config ? st.config.error : null),
      st.busy && st.busy.live_hints != null ? line("방송 상태 힌트", `${st.busy.live_hints}개`) : null,
      s.link && s.link.worker_version_warning ? el("div", { class: "field-note", text: s.link.worker_version_warning }) : null]);
    if (cfg && s.config) { cfg.applied_rev = s.config.applied_rev; if (st.config) { cfg.error_text = st.config.error_text; } showApplied(cfg); }
  }

  if ($("spanel-watch")) {
    registerSettingsPart("watch", {
      form: "watch-set-form",
      ownApi: true,
      values: () => (configEdits().length ? { watch_unsaved: true } : {}),
      fill: discardConfig,
      load: loadConfig,
      hash: () => watchSetHash(),
      fromHash: (sub) => selectWatchSetPart(sub || "login", { push: false }),
      hashChange: (sub) => selectWatchSetPart(sub || "login", { push: false }),
      bind() {
        filled = configValues();
        for (const name of WATCH_SET_PARTS) {
          $(`watch-set-stab-${name}`).addEventListener("click", () => selectWatchSetPart(name));
        }
        $("watch-set-tabs").addEventListener("keydown", (event) => {
          const i = WATCH_SET_PARTS.indexOf(watchSetPart);
          const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: WATCH_SET_PARTS.length - 1 }[event.key];
          if (next === undefined) return;
          event.preventDefault();
          selectWatchSetPart(WATCH_SET_PARTS[(next + WATCH_SET_PARTS.length) % WATCH_SET_PARTS.length], { focus: true });
        });
        for (const form of Object.keys(GROUPS)) {
          $(form).addEventListener("submit", (e) => { e.preventDefault(); saveGroup(form); });
        }
        const panel = $("spanel-watch");
        new MutationObserver(() => { if (!panel.hidden) loadConfig(); }).observe(panel, { attributes: true, attributeFilter: ["hidden"] });
        setInterval(() => { if (!panel.hidden && !document.hidden && currentView === "settings") loadState(); }, 5000);
      },
    });
  }

  // ---- 채널 카드 펼친 창의 시청 칸(중심부 registerChannelPart 접점, 데이터는 요약 API) ----
  // 요약 API는 창이 열린 동안만 5초마다. 그림 읽기는 화면 전체에서 10초에 한 번(ETag), 새로 가져오기는 서버가 전역 30초로 막는다
  const SUMMARY_MS = 5000;
  const SHOT_READ_S = 10;
  const SHOT_CACHE_MAX = 40;
  const shotReads = typeof makeCooldown === "function" ? makeCooldown(SHOT_READ_S) : null;
  const shotCache = new Map(); // 채널 → { url(data:), etag, at }
  let shotUntil = 0; // 서버 쿨다운이 끝나는 시각(ms). 모든 창이 함께 쓴다

  const hhmm = (ts) => (ts ? formatWhen(ts, { date: false }) : "-");
  const ago = (ms) => {
    const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
    return s < 60 ? `${s}초 전` : s < 3600 ? `${Math.floor(s / 60)}분 전` : formatWhen(ms);
  };
  const comma = (v) => String(Math.trunc(Number(v))).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const num = (v) => (v == null ? "-" : comma(v));
  const plus = (v) => (v == null ? "-" : `+${comma(v)}`);

  function asDataUrl(blob) {
    return new Promise((ok, fail) => {
      const r = new FileReader();
      r.onload = () => ok(r.result);
      r.onerror = () => fail(r.error);
      r.readAsDataURL(blob);
    });
  }

  // 채널 그림 읽기. 쿨다운 안이면 메모리에 있는 것을 다시 쓴다. after가 참이면(새로 가져오기 끝) 쿨다운을 새로 잡고 읽는다
  async function readChannelShot(cid, after) {
    const c = shotCache.get(cid) || null;
    if (shotReads) {
      if (after) shotReads.hold(SHOT_READ_S);
      else if (!shotReads.take()) return c;
    }
    let resp;
    try {
      resp = await fetch(lrUrl(`/api/watch/channel/${cid}/shot`), {
        headers: c && c.etag ? { "If-None-Match": c.etag } : {}, credentials: "same-origin", cache: "no-store" });
    } catch (e) { return c; }
    if (resp.status === 304 && c) { c.at = Date.now(); return c; }
    if (resp.status === 404) { shotCache.delete(cid); return null; }
    if (!resp.ok) return c;
    try {
      const entry = { url: await asDataUrl(await resp.blob()), etag: resp.headers.get("ETag") || "", at: Date.now() };
      shotCache.delete(cid);
      shotCache.set(cid, entry);
      while (shotCache.size > SHOT_CACHE_MAX) shotCache.delete(shotCache.keys().next().value);
      return entry;
    } catch (e) { return c; }
  }

  function ring(value, max) {
    const size = 96;
    const stroke = 8;
    const r = (size - stroke) / 2;
    const c = 2 * Math.PI * r;
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", `0 0 ${size} ${size}`);
    svg.setAttribute("aria-hidden", "true");
    for (const [cls, dash] of [["watch-ring-track", null], ["watch-ring-bar", value > 0 ? `${c * Math.min(1, value / max)} ${c}` : `0 ${c}`]]) {
      const circle = document.createElementNS(SVG, "circle");
      for (const [k, v] of Object.entries({ cx: size / 2, cy: size / 2, r, fill: "none", "stroke-width": stroke, class: cls })) circle.setAttribute(k, v);
      if (dash) { circle.setAttribute("stroke-dasharray", dash); circle.setAttribute("stroke-linecap", "round"); }
      svg.append(circle);
    }
    return el("div", { class: "watch-ring", role: "img", "aria-label": `1시간 보상 ${value}/${max}분` }, svg,
      el("div", { class: "watch-ring-v" }, el("div", { class: "watch-ring-n" }, String(value), el("small", { text: `/${max}분` })),
        el("div", { class: "lbl", text: "1시간 보상" })));
  }

  const PILL = { watching: "ok", queued: "off", offline: "off", off: "off", no_login: "warn", unknown: "off",
    paused: "off", rest: "off", inactive: "off", not_candidate: "off" };

  // 요약(데이터) → 칸(표시). 배치는 중심부 격자가 정하고 여기서는 칸의 내용만 만든다
  function summaryView(sum) {
    const st = sum.state;
    const w = sum.watch || null;
    let pill = sum.state_text;
    if (st === "queued" && sum.position) pill = `대기 ${sum.position}순위`;
    const lines = [];
    if (w) {
      lines.push([w.quality, w.since ? `${hhmm(w.since)}부터` : null].filter(Boolean).join(" · "));
      if (w.together) lines.push("녹화와 같은 채널");
    } else if (st === "queued" && sum.current && sum.current.name) {
      lines.push(`지금은 ${sum.current.name} 시청 중`);
    }
    if (sum.hint) lines.push(sum.hint);
    const today = sum.today || {};
    const cells = [{ key: "today", order: 10, label: "오늘", value: sum.today ? plus(today.total) : "-" }];
    if (w) cells.push({ key: "balance", order: 20, label: "잔액", value: num(sum.balance) });  // 대기 = 오늘 받은 것만
    if (w) cells.push({ key: "accrual", order: 40, label: "적립 확인", value: w.accrual_text || "-",
      tone: w.accrual === "ok" ? "ok" : w.accrual ? "warn" : "" });
    return { pill, tone: PILL[st] || "off", lines: lines.filter(Boolean), minutes: w && w.hour_minutes != null ? w.hour_minutes : 0,
      showRing: Boolean(w), cells, slots: w ? w.slots : null, slotNow: w ? w.slot_now : null,
      slotNote: w ? `마지막 ${hhmm(w.last_watch)} · 다음 약 ${hhmm(w.next_watch)}` : "",
      watching: st === "watching", shotAt: sum.shot && sum.shot.at, shotKind: sum.shot && sum.shot.kind };
  }

  function openChannelPart(ch, slot) {
    if (ch.platform !== "chzzk") return null;
    const cid = ch.channel_id;
    let timer = null;
    let tick = null;
    let closed = false;
    let view = null;
    let busy = false;
    const shotBtn = el("button", { class: "btn small", type: "button", text: "새로 가져오기", onclick: () => takeShot() });

    function showGauge(v) {
      const head = el("div", { class: "watch-gauge-text" },
        el("span", { class: `watch-pill ${v.tone}`, text: v.pill }),
        ...v.lines.map((t) => el("div", { class: "lbl watch-gauge-line ell", text: t, title: t })));
      slot.board.replaceChildren(...(v.showRing ? [ring(v.minutes, 60), head] : [head]));
      slot.board.classList.toggle("watch-gauge-flat", !v.showRing);
      if (!v.slots) { slot.foot.replaceChildren(); return; }
      const cells = v.slots.map((on, i) => el("i", { class: on ? "on" : i === v.slotNow ? "now" : "" }));
      slot.foot.replaceChildren(el("div", { class: "watch-slot-head" }, el("span", { class: "lbl", text: "이번 시간 5분 적립" }),
        el("span", { class: "lbl watch-slot-note", text: v.slotNote })), el("div", { class: "watch-slots", role: "img",
        "aria-label": `5분 적립 ${v.slots.filter(Boolean).length}칸` }, ...cells));
    }

    function showShotButton() {
      const left = Math.max(0, Math.ceil((shotUntil - Date.now()) / 1000));
      shotBtn.disabled = busy || left > 0;
      shotBtn.textContent = busy ? "가져오는 중" : left > 0 ? `새로 가져오기 ${left}초` : "새로 가져오기";
      slot.media.action(view && view.watching ? shotBtn : null);
    }

    function showShot(entry) {
      if (!entry || !view || !view.shotAt) {
        if (slot.media.reset) slot.media.reset();
        return;
      }
      const img = el("img", { class: "watch-expand-shot", alt: "", src: entry.url });
      const at = Date.parse(view.shotAt);
      slot.media.show(img, view.shotKind === "watching" ? `시청 화면 · ${ago(at)}` : `마지막으로 본 화면 · ${formatWhen(at)}`);
    }

    async function refresh() {
      const sum = await api("GET", `/api/watch/channel/${cid}`).catch(() => null);
      if (closed || !sum) return;
      if (sum.shot_left) shotUntil = Math.max(shotUntil, Date.now() + sum.shot_left * 1000);
      view = summaryView(sum);
      showGauge(view);
      slot.cells(view.cells);
      showShotButton();
      const cached = shotCache.get(cid);
      if (view.shotAt) showShot(cached || null);
      const fresh = cached && cached.at >= Date.parse(view.shotAt);
      if (view.shotAt && !fresh) {
        const got = await readChannelShot(cid, false);
        if (!closed) showShot(got);
      }
      slot.refit();
    }

    async function takeShot() {
      busy = true;
      showShotButton();
      try {
        const r = await api("POST", "/api/watch/cmd", { name: "shot" });
        shotUntil = Date.now() + 30000;
        const end = Date.now() + 130000;
        let done = null;
        while (!closed && Date.now() < end && r && r.id) {
          await new Promise((ok) => setTimeout(ok, 2000));
          const s = await api("GET", "/api/watch/state").catch(() => null);
          done = s && s.commands && s.commands.recent.find((c) => c.id === r.id);
          if (done) break;
        }
        if (closed) return;
        if (done && done.ok) { showShot(await readChannelShot(cid, true)); await refresh(); }
        else if (done) toast(done.msg === "no_shot" ? "가져올 화면이 없습니다" : (done.code_text || "화면을 가져오지 못했습니다"), true);
      } catch (e) {
        if (e.data && e.data.left) shotUntil = Date.now() + e.data.left * 1000;
        toast(e.message, true);
      } finally {
        busy = false;
        if (!closed) showShotButton();
      }
    }

    // 쿨다운 동안 이미 받아 둔 그림이 있으면 바로 보인다(요약을 받기 전)
    refresh();
    timer = setInterval(() => { if (!document.hidden) refresh(); }, SUMMARY_MS);
    tick = setInterval(showShotButton, 1000);
    return {
      update() { /* 녹화 값은 중심부가 고친다. 시청 값은 5초 주기로 */ },
      close() { closed = true; clearInterval(timer); clearInterval(tick); },
    };
  }

  // 채널 수정 창의 "통나무 모으기" 칸(치지직 채널만)
  function editChannelPart(ch, box) {
    if (ch.platform !== "chzzk") return null;
    const info = (ch.ext || {}).chzzk_log_ssalmuk || {};
    const was = info.collect !== false;
    const input = el("input", { type: "checkbox" });
    input.checked = was;
    box.append(el("label", { class: "check" }, input, "통나무 모으기"),
      el("p", { class: "muted field-note", text: "끄면 이 채널은 자동 시청 후보에서 빠집니다. 녹화에는 영향이 없습니다." }));
    return {
      async save() {
        if (input.checked === was) return;
        await api("POST", "/api/watch/collect", { id: ch.channel_id, collect: input.checked });
      },
    };
  }

  if (typeof registerChannelPart === "function") {
    registerChannelPart({ name: "chzzk_log_ssalmuk", open: openChannelPart, edit: editChannelPart });
  }
})();
