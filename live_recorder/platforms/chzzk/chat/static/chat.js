"use strict";
(function () {
  if (!$("view-chat")) return;
  const id = name => $("chat-" + name);
  const labels = { recording:"녹화", manual:"직접", follow:"팔로우", connected:"연결됨", stopped:"중지",
    retry:"재시도", restricted:"로그인 확인", throttled:"요청 제한", low_space:"공간 부족", starting:"연결 중",
    switching:"방송 전환", error:"오류", donation:"후원", subscription:"구독", system:"시스템" };
  const KEY_RE = /^[a-f0-9]{32}$/;
  const NICK_COLORS = 12;  // chat.css의 .chat-nc0~11
  const WEEKDAYS = "목금토일월화수";  // 1970-01-01은 목요일
  const menu = createRowMenu("chat-menu");
  const day = ms => formatWhen(ms, {time:false, shapes:{date:"YYYY-MM-DD", time:"HH:MM"}});  // KST 날짜
  const stamp = ms => formatWhen(ms, {seconds:true});  // 날짜·시각 글자는 formatWhen 한 곳에서
  const get = (path, args={}) => api("GET", "/api/chat/" + path + "?" + new URLSearchParams(args));
  const button = (text, fn) => el("button", {text, class:"btn", type:"button", onclick:fn});
  const note = text => el("span", {class:"muted", text});
  const penalized = row => row.state === "restricted" && row.reason === "penalized";
  const failing = row => "방송 상태 확인 " + Math.floor(row.failing / 60) + "분째 실패";
  const failingHint = "방송이 이미 끝났거나, 채팅이 바뀌기 전 방송 정보로 저장되고 있을 수 있습니다";
  let state, active, session, sequence = 0, cursor = 0, loading = false, requestId = 0;
  let lastDay = "";  // 채팅창 맨 아래 줄의 한국 날짜. 이어 읽을 때 구분 줄이 겹치지 않게 한다
  let stateReading = null;
  const fields = { recording: "recording", delete: "allow-delete", limit: "limit", gap: "gap" };
  let filled = {};

  function chatFields() {
    return Object.fromEntries(Object.entries(fields).map(([key, name]) => {
      const field = id(name);
      return [key, field.type === "checkbox" ? field.checked : field.value];
    }));
  }

  function fillChatFields(values) {
    for (const [key, value] of Object.entries(values)) {
      const field = id(fields[key]);
      if (field.type === "checkbox") field.checked = value;
      else field.value = value;
    }
  }

  function chatEdits(base = filled) {
    return Object.fromEntries(Object.entries(chatFields()).filter(([key, value]) => value !== base[key]));
  }
  function health(s) {
    state = s;
    const rows = Object.values(s.channels);
    const connected = rows.filter(x => x.state === "connected").length;
    const text = s.broken ? "설정 확인 필요" : !s.online ? "작업기 응답 대기" :
      "연결 " + connected + " · 상한 초과 대기 " + s.waiting.length;
    const failed = s.rows.filter(r => s.channels[r.id]?.failing);
    id("health").replaceChildren(text, ...(failed.length ? [" ", el("span", {class:"badge warn",
      text:"방송 상태 확인 실패 " + failed.length + "곳", title:failed.map(r => r.name + " " + failing(s.channels[r.id])).join("\n")})] : []));
    id("info").textContent = text + " · 압축 " + (s.storage.compressed || 0) + "건 · 이미지 대기 " + (s.storage.pendingImages || 0) + "건";
    id("events").replaceChildren(...s.events.slice().reverse().map(e =>
      el("li", {text:stamp(e.at*1000) + " · " + (s.rows.find(c => c.id === e.id)?.name || "이전 채널") + " · " +
        (penalized(e) ? "채팅방 제재" : labels[e.state])})));
  }
  async function update() {
    const apply = settingsReadOrder.start("chat-state");
    const pending = (async () => {
      const s = await act(() => get("state"));
      if (s && apply()) renderSettings(s);
    })();
    stateReading = pending;
    try {
      await pending;
    } finally {
      if (stateReading === pending) stateReading = null;
    }
  }
  function renderSettings(s, keep = chatEdits()) {
    health(s);
    const cfg = s.settings;
    fillChatFields({ recording: cfg.recording, delete: cfg.delete, limit: cfg.limit, gap: cfg.gap ?? 15 });
    filled = chatFields();
    fillChatFields(keep);
    id("channels").replaceChildren(...s.rows.map(r => {
      const index = cfg.channels.findIndex(c => c.id === r.id);
      const current = s.channels[r.id];
      const status = !r.enabled ? "중지" : s.waiting.includes(r.id) ? "상한 초과로 대기" :
        (s.idle || []).includes(r.id) ? "방송 꺼짐 · 확인만" :
        s.online && current ? (penalized(current) ? "이 계정이 이 채팅방에서 제재되었습니다. 약 5분 뒤 다시 시도합니다" :
          labels[current.state]) + " · " + current.recorded + "건" : "대기";
      const line = el("div", {class:"row"}, note(labels[r.source]), el("strong", {text:r.name}), note(status));
      if (r.enabled && current?.failing) line.append(el("span", {class:"badge warn", text:failing(current), title:failingHint}));
      line.append(button(r.enabled ? "수집 중지" : "수집 시작", () => change(next => {
        if (r.source === "recording") next.excluded = r.enabled ? [...next.excluded,r.id] : next.excluded.filter(x => x !== r.id);
        else next.channels[index].enabled = !r.enabled;
      })));
      if (r.source !== "recording") {
        const previous = cfg.channels.map(c => c.source).lastIndexOf(r.source,index-1);
        if (index > 0 && previous >= 0) line.append(button("위로", () => change(next => {
          const a = next.channels;
          [a[index],a[previous]] = [a[previous],a[index]];
        })));
        line.append(button("목록에서 빼기", () => change(next => next.channels.splice(index,1))));
      }
      return line;
    }));
    id("follows").replaceChildren(...s.follows.map(f => {
      const item = cfg.channels.find(c => c.id === f.id && c.source === "follow");
      const locked = s.rows.some(r => r.id === f.id && r.source !== "follow");
      const box = el("input", {type:"checkbox", checked:!!item, disabled:locked});
      box.addEventListener("change", () => change(next => {
        if (box.checked) next.channels.push({id:f.id,name:f.name,enabled:true,source:"follow"});
        else next.channels = next.channels.filter(c => c.id !== f.id);
      }));
      return el("label", {}, box, " " + f.name + (locked ? " (이미 등록됨)" : ""));
    }));
    if (!s.follows.length) id("follows").append(note("치지직 로그인 후 목록을 불러옵니다."));
  }
  async function change(fn) {
    if (loading) {
      toast("앞의 저장이 끝난 뒤 다시 저장하십시오", true);
      return;
    }
    loading = true;
    try {
      if (!state) {
        await (stateReading || update());
        if (!state) return;
      }
      const next = structuredClone(state.settings);
      const sent = fn ? undefined : chatFields();
      if (fn) {
        fn(next);
      } else {
        Object.assign(next, {
          recording: sent.recording, delete: sent.delete, limit: Number(sent.limit), gap: Number(sent.gap),
        });
      }
      const result = await act(() => api("PUT", "/api/chat/settings", next), "채팅 설정을 저장했습니다");
      if (result) {
        settingsReadOrder.invalidate("chat-state");
        renderSettings(result, chatEdits(sent));
      } else {
        renderSettings(state);
      }
      return result;
    } finally {
      loading = false;
    }
  }
  registerSettingsPart("chat", {
    form: "chat-set-form", ownApi: true, load: update,
    values: () => (Object.keys(chatEdits()).length ? { chat_unsaved: true } : {}),
    fill: () => fillChatFields(filled),
    bind() {
      filled = chatFields();
      id("apply").onclick = () => change();
      id("add").onsubmit = async e => {
        e.preventDefault();
        const row = {id:id("id").value.trim(), name:id("name").value.trim(), source:"manual", enabled:false};
        if (await change(next => next.channels.push(row))) id("add").reset();
      };
      new MutationObserver(() => { if (!$("spanel-chat").hidden) update(); })
        .observe($("spanel-chat"), {attributes:true, attributeFilter:["hidden"]});
      const form = $("apikeys-form");
      if (form && !id("key")) form.querySelector(".form-actions").before(
        el("label", {}, el("input", {type:"checkbox", id:"chat-key"}), " 채팅 읽기 (조회·MCP)"),
        el("label", {}, el("input", {type:"checkbox", id:"chat-export-key"}), " 채팅 원본 내보내기 (아카이브용, 원문 ID 포함)"));
    }
  });
  function nickHash(name) {
    let n = 0;
    for (const c of String(name || "")) n = (n * 31 + c.charCodeAt(0)) >>> 0;
    return n;
  }
  function image(key, attrs) {
    return el("img", {src:lrUrl("/api/chat/image/" + key), loading:"lazy", ...attrs});
  }
  function lookImages(keys, box, cls) {
    const good = Array.isArray(keys) ? keys.filter(key => typeof key === "string" && KEY_RE.test(key)) : [];
    return good.length ? el("span", {class:box}, ...good.map(key => image(key, {class:cls, alt:""}))) : null;
  }
  function messageNodes(text, icons) {
    return text.split(/(\{:[^{}]{1,100}:\})/g).filter(Boolean).map(part => {
      const name = part.startsWith("{:") && part.endsWith(":}") ? part.slice(2,-2) : "";
      const key = name && icons && Object.hasOwn(icons, name) ? icons[name] : "";
      return typeof key === "string" && KEY_RE.test(key) ? image(key, {alt:part, title:part}) : document.createTextNode(part);
    });
  }
  function dayLine(at, date) {
    const idx = Math.floor(Date.parse(date + "T00:00:00Z") / 86400000);
    const suffix = Number.isFinite(idx) ? " (" + WEEKDAYS[((idx % 7) + 7) % 7] + ")" : "";
    return el("li", {class:"chat-sep-line", role:"separator",
      text:formatWhen(at, {time:false, shapes:{date:"M월 D일", time:"HH:MM"}}) + suffix});
  }
  function line(row) {
    const message = row.message || "";
    const event = labels[row.event] || "";
    const nickname = row.nickname || "익명";
    const color = Number.isInteger(row.color) && row.color >= 0 && row.color < NICK_COLORS ? row.color : nickHash(row.nickname) % NICK_COLORS;
    const prefix = event && message ? event + " " : event;
    const body = prefix + (message || (event ? "" : "(내용 없음)"));
    const title = [stamp(row.at), event].filter(Boolean).join(" · ");
    const open = (x, y) => {
      if (!node.isConnected || document.body.dataset.view !== "chat") return;
      menu.open(x, y, {title, anchor:node, items:[
        {id:"copy", label:"채팅 내용 복사", icon:"⧉", run:() => act(() => navigator.clipboard.writeText(message), "복사했습니다")},
      ]});
    };
    const actions = message ? {tabindex:"0", "aria-haspopup":"menu", onkeydown:e => {
      if (e.key !== "ContextMenu" && !(e.shiftKey && e.key === "F10")) return;
      e.preventDefault();
      const rect = node.getBoundingClientRect();
      open(rect.left, rect.bottom);
    }} : {};
    const node = el("li", {class:"chat-line", title, "aria-label":nickname + " " + body + " · " + title, ...actions},
      lookImages(row.look?.badges, "chat-badges", "chat-badge-img"),
      el("span", {class:"chat-nick chat-nc" + color, text:nickname}),
      lookImages(row.look?.marks, "chat-marks", "chat-mark-img"),
      el("span", {class:"chat-msg"}, ...(message ? [prefix, ...messageNodes(message, row.icons)] : [body])));
    if (message) menu.bindRow(node, open);
    return node;
  }
  // 줄 목록. 한국 날짜가 바뀌는 곳마다 구분 줄을 넣는다
  function lineNodes(rows) {
    return rows.flatMap(row => {
      const date = day(row.at);
      if (!date || date === lastDay) return [line(row)];
      lastDay = date;
      return [dayLine(row.at, date), line(row)];
    });
  }
  function clearLines() {
    menu.close();
    lastDay = "";
    id("lines").replaceChildren();
  }
  async function read(reset) {
    if (!active || !reset && id("more").disabled) return;
    const token = ++requestId;
    if (reset) { cursor = 0; clearLines(); id("lines").scrollTop = 0; }
    id("more").disabled = true;
    const args = {broadcast:active.id, field:id("field").value, q:id("query").value, offset:cursor};
    const result = await act(() => get("messages",args));
    if (token !== requestId) return;
    if (!result) { id("more").disabled = false; return; }
    cursor += result.rows.length;
    id("count").textContent = cursor + " / " + result.total + "건";
    id("lines").append(...lineNodes(result.rows));
    if (!cursor) id("lines").append(el("li", {class:"chat-empty", text:"조건에 맞는 채팅이 없습니다."}));
    id("more").disabled = cursor >= result.total;
  }
  function select(item) {
    active = item;
    requestId++;
    id("query").value = "";
    clearLines();
    id("ranking").hidden = true;
    id("actions").hidden = !item;
    id("title").textContent = item ? item.title || item.streamer : "저장된 방송이 없습니다";
    id("count").textContent = "";
    for (const b of id("list").children) b.setAttribute("aria-pressed", String(b.dataset.key === item?.id));
    if (!item) return;
    id("download").href = lrUrl("/api/chat/download?broadcast=" + encodeURIComponent(item.id));
    id("delete").hidden = !item.sealed || !state?.settings.delete;
    read(true);
  }
  async function list() {
    const token = ++sequence;
    const date = id("day").value;
    const args = session ? {session} : date ? {from:date,to:date} : {from:day(Date.now()-172800000),to:day(Date.now())};
    const items = await act(() => get("broadcasts",args));
    if (token !== sequence || !items) return;
    id("list").replaceChildren(...items.map(item => el("button", {type:"button",dataset:{key:item.id},onclick:() => select(item)},
      note(stamp((item.started || item.opened)*1000)), el("strong",{text:item.streamer + " · " + (item.kind === "live" ? "방송 중" : "방송 밖")}),
      note(item.messages + "건 · " + item.participants + "명" + (item.recorded ? " · 녹화 기록" : "")))));
    select(items.find(x => x.id === active?.id) || items[0]);
  }
  registerView("chat", {
    async load() { await update(); await list(); },
    tick:update,
    leave() { menu.close(); return true; },
    openSession(value) { session = value; id("day").value = ""; show("chat"); },
    // 기록 화면의 세션에 채팅 열기를 낼 수 있는가. 플랫폼 값이 없는 옛 세션도 이 화면의 것이다
    canOpenSession(s) { return Boolean(s.live_id) && (!s.platform || s.platform === "chzzk"); },
    bind() {
      // 하위 탭(다른 확장이 더한 화면). 고른 화면 이름을 chat-pane 사건으로 알린다
      const tabs = [...document.querySelectorAll("#chat-tabs [data-chat-pane]")];
      id("tabs").hidden = tabs.length < 2;
      for (const tab of tabs) tab.onclick = () => {
        for (const t of tabs) t.setAttribute("aria-selected", String(t === tab));
        for (const pane of document.querySelectorAll("#view-chat [data-chat-pane-id]")) pane.hidden = pane.dataset.chatPaneId !== tab.dataset.chatPane;
        document.dispatchEvent(new CustomEvent("chat-pane", {detail: tab.dataset.chatPane}));
      };
      id("recent").onclick = () => {session = null; id("day").value = ""; list();};
      id("day").onchange = () => {session = null; list();};
      id("refresh").onclick = list;
      id("search").onsubmit = e => { e.preventDefault(); read(true); };
      id("more").onclick = () => read(false);
      id("lines").onscroll = e => {
        const box = e.target;
        if (box.scrollHeight - box.scrollTop - box.clientHeight < 45) read(false);
      };
      id("people").onclick = async () => {
        if (!id("ranking").hidden) {id("ranking").hidden = true; return;}
        const item = active;
        const rows = await act(() => get("participants",{broadcast:item.id}));
        if (!rows || active !== item) return;
        id("ranking").replaceChildren(...rows.map(x => el("li",{text:x.nickname + " · " + x.count + "건"})));
        id("ranking").hidden = false;
      };
      id("delete").onclick = async e => {
        const item = active;
        if (!await inlineConfirm(id("actions"), "이 채팅 기록을 영구 삭제할까요?", "삭제", {trigger:e.currentTarget})) return;
        if (await act(() => api("POST","/api/chat/delete",{broadcast:item.id}),"작업기에 삭제를 요청했습니다")) setTimeout(list,5000);
      };
    }
  });
})();
