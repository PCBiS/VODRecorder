"use strict";
// 시청 화면 스크립트(watch.js)를 가짜 DOM과 가짜 뼈대 함수로 Node vm에서 돌린다(시험 보조).
//   node ssalmuk_watch_boot.js <watch.js 경로>
// 결과(JSON): view 명령을 보낸 시각들, innerHTML 같은 쓰기 시도, 서버 글이 들어간 요소의 textContent
const fs = require("fs");
const vm = require("vm");

const file = process.argv[2];
let now = 1_000_000;
const sent = [];
const htmlWrites = [];
const nodes = {};
let pendingView = false;

function node(tag, id) {
  const base = {
    tagName: String(tag).toUpperCase(), id: id || "", hidden: false, textContent: "", value: "", checked: false,
    type: "", children: [], dataset: {}, attrs: {}, listeners: {},
    append(...c) { base.children.push(...c); },
    replaceChildren(...c) { base.children = c; },
    addEventListener(t, fn) { (base.listeners[t] ||= []).push(fn); },
    setAttribute(k, v) { base.attrs[k] = String(v); },
  };
  return new Proxy(base, {
    set(t, k, v) {
      if (["innerHTML", "outerHTML"].includes(k)) htmlWrites.push(k);
      t[k] = v;
      return true;
    },
    get(t, k) {
      if (k === "insertAdjacentHTML") return () => htmlWrites.push(k);
      return t[k];
    },
  });
}

function $(id) {
  if (!nodes[id]) nodes[id] = node("div", id);
  return nodes[id];
}

function el(tag, attrs, ...children) {
  const n = node(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v);
  }
  for (const c of children) if (c != null) n.append(c);
  return n;
}

function state() {
  return {
    link: { state: "ok", text: "<b>동작 중</b>", worker_version_warning: "" },
    worker: { worker: "1", core: "2", chrome: "3", dev: false },
    dev: false,
    status: null,
    rest: null,
    alerts: ["<img src=x onerror=alert(1)>"],
    cookie: { present: false, names: [], inbox: {} },
    commands: { pending: pendingView ? [{ id: "a", name: "view", name_text: "보기", sent_at: null }] : [], recent: [] },
    recording_n: 0,
    config: { rev: 1, applied_rev: 1 },
  };
}

async function api(method, path, body) {
  if (method === "POST" && path === "/api/watch/cmd") {
    sent.push({ at: now, name: body.name });
    if (body.name === "view") pendingView = true;
    return { id: "x" };
  }
  if (path === "/api/watch/state") return state();
  if (path.startsWith("/api/watch/channels")) return { group: [], follows: [], pin: "", current: null, truncated: false, include_followings: true };
  if (path.startsWith("/api/watch/balances")) return { rows: [] };
  if (path.startsWith("/api/watch/events")) return { rows: [], more: false, total: 0 };
  if (path.startsWith("/api/watch/daily")) return { days: [], day: null, text: null };
  return {};
}

const views = {};
const sandbox = {
  $, el, api,
  act: async (fn) => { try { return await fn(); } catch (e) { return null; } },
  toast: () => {}, formatWhen: (v) => String(v),
  registerView: (name, spec) => { views[name] = spec; },
  registerBackground: () => {}, registerSettingsPart: () => {},
  currentView: "watch",
  confirm: () => false,
  setInterval: () => 0, setTimeout: (fn) => { fn(); return 0; },
  MutationObserver: class { observe() {} },
  document: { hidden: false },
  Date: { now: () => now },
  JSON, Promise, Object, Array, String, Number, Boolean, Math, encodeURIComponent,
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(file, "utf8"), sandbox, { filename: "watch.js" });

const flush = () => new Promise((ok) => setImmediate(ok));

(async () => {
  const spec = views.watch;
  spec.bind();
  spec.enter(false);
  await spec.load();
  await flush();
  const afterEnter = sent.filter((x) => x.name === "view").length;
  // 결과가 오면(기다리는 view가 없어짐) 60초 안에는 다시 보내지 않는다
  pendingView = false;
  now += 30_000;
  await spec.tick();
  await flush();
  const after30 = sent.filter((x) => x.name === "view").length;
  now += 31_000;
  await spec.tick();
  await flush();
  const after61 = sent.filter((x) => x.name === "view").length;
  // 앞선 view를 기다리는 중이면 60초가 지나도 보내지 않는다
  now += 61_000;
  await spec.tick();
  await flush();
  const whilePending = sent.filter((x) => x.name === "view").length;
  const alert = $("watch-alert");
  process.stdout.write(JSON.stringify({
    afterEnter, after30, after61, whilePending, htmlWrites,
    stateText: $("watch-state").textContent,
    alertTexts: alert.children.map((c) => c.textContent),
  }));
})().catch((e) => { process.stdout.write(JSON.stringify({ error: String(e && e.stack || e) })); });
