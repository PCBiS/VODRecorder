"use strict";
// 후처리(재인코딩) 확장. 뼈대의 el·api·act만 쓴다
// 파일 탭(중심부의 window.lrFiles): 위쪽 작업 요약, 영상 열, 오른쪽 클릭 메뉴의 후처리. 설정 > 후처리: 설정만
// 인코딩은 작업기 컨테이너가 한다. 이 화면은 녹화기에 요청하고, 녹화기가 작업 폴더로 작업기에 전한다
const RE_STATE = { ok: "쓸 수 있음", failed: "시험 실패", missing: "없음", mock: "모의" };
const RE_JOB = { queued: "대기", waiting: "녹화 끝나기를 기다림", running: "인코딩 중", paused: "멈춤", verifying: "검증 중",
  done: "완료", failed: "실패", canceled: "취소" };
const RE_CHECK = { codec: "코덱", duration: "길이", decode_errors: "끝까지 풀림", frames: "프레임 수", quality: "화질 비교" };
// 품질 방식 한 줄 설명
const RE_RATE_HELP = {
  crf: "품질을 고정합니다. 장면이 복잡하면 파일이 커지고 단순하면 작아집니다. 보관용으로 가장 무난합니다.",
  cq: "NVENC의 품질 목표 방식입니다(VBR에 CQ 값). CRF와 비슷하게 씁니다.",
  icq: "인텔 GPU의 품질 목표 방식입니다. CRF와 비슷하게 씁니다. 인텔이 아닌 장치에서는 시험을 통과하지 못합니다.",
  cqp: "양자화 값을 고정합니다. 단순하지만 같은 숫자에서 CRF·ICQ보다 파일이 큰 편입니다.",
  vbr: "평균 비트레이트를 맞춥니다(순간 상한은 1.5배). 파일 크기를 미리 가늠할 때 씁니다.",
  cbr: "비트레이트를 고정합니다. 단순한 장면에서도 같은 크기를 써서 보관용으로는 낭비가 큽니다.",
};
const RE_WHILE = { pause: "멈춤(기본)", continue: "계속(작업기 CPU 몫은 낮게)" };
const RE_WORKER = { unconfigured: "설정 안 됨", absent: "소식 없음", stale: "응답 없음", ok: "동작 중" };
const RE_NAME_DEFAULT = "{name}.re-{codec}";
const RE_CONTAINERS = [["mp4", "MP4"], ["mkv", "MKV"]];
// 결과 이름(서버 client.result_name과 같은 규칙): 원본을 두면 이름 규칙, 지우면 원본 이름(확장자는 형식)
function reStem(name) { const i = name.lastIndexOf("."); return i > 0 ? name.slice(0, i) : name; }
function reSideName(c, name, codec, container) {
  const stem = reStem(name);
  const out = `${(c.name_template || RE_NAME_DEFAULT).replaceAll("{codec}", codec).replaceAll("{name}", stem)}.${container}`;
  return out === name ? `${stem}.re-${codec}.${container}` : out;
}
function reFinalName(name, container) { return `${reStem(name)}.${container}`; }

function reDur(s) { return s == null ? "-" : hms(Math.round(s)); }
function reSel(name, options, value) {
  const s = el("select", { name });
  for (const [v, label] of options) s.append(el("option", { value: v, text: label }));
  if (value != null) s.value = value;
  return s;
}
function reBar(pct, cls) { // CSP가 style 속성을 막으므로 스크립트로 너비를 넣는다
  const fill = el("i"); fill.style.width = `${pct}%`;
  const bar = el("div", { class: cls || "re-bar" }, fill);
  bar.fill = fill;
  return bar;
}

// ---- 후처리 설정 ----
// ---- 후처리 설정 ----
function reConfigPanel() {
  const c = reConfig;
  const form = el("form", { class: "panel", autocomplete: "off" });
  const enabled = el("input", { name: "enabled", type: "checkbox" }); enabled.checked = Boolean(c.enabled);
  const codec = reSel("codec", [["hevc", "HEVC (H.265)"], ["h264", "H.264"], ["av1", "AV1"]], c.codec);
  const method = el("select", { name: "method" });
  const device = el("select", { name: "device" });
  const speed = reSel("speed", [["fast", "빠르게(파일이 조금 커짐)"], ["balanced", "균형"], ["quality", "느리게(같은 품질에 더 작게)"]], c.speed);
  const quality = el("input", { name: "quality", type: "number", min: "10", max: "45", value: String(c.quality) });
  const rate = el("select", { name: "rate" });
  const bitrate = el("input", { name: "bitrate", type: "number", min: "300", max: "100000", step: "100", value: String(c.bitrate || 6000) });
  const qualityBox = el("label", {}, "품질(낮을수록 좋고 큼, 10~45)", quality);
  const bitrateBox = el("label", {}, "비트레이트(kbps, 300~100000)", bitrate);
  const rateNote = el("p", { class: "muted field-note span2" });
  const whileRec = reSel("while_recording", Object.entries(RE_WHILE), c.while_recording || "pause");
  const whileNote = el("p", { class: "muted field-note span2" });
  const keep = reSel("keep_original", [["1", "그대로 둠(옆에 새 파일을 만듦)"], ["0", "검증을 통과하면 원본 삭제"]], c.keep_original ? "1" : "0");
  const minSaving = el("input", { name: "min_saving", type: "number", min: "0", max: "90", step: "1", value: String(c.min_saving ?? 20) });
  const minBox = el("label", {}, "최소 절감률(%, 0이면 안 봄)", minSaving);
  const containers = c.containers || ["mp4"];
  const container = el("select", { name: "container" }, ...RE_CONTAINERS.map(([v, t]) => el("option", { value: v, text: containers.includes(v) ? t : `${t} — 작업기가 아직 못 만듦`, disabled: !containers.includes(v) && v !== c.container })));
  container.value = c.container || "mp4";
  const nameT = el("input", { name: "name_template", type: "text", maxlength: "100", value: c.name_template || RE_NAME_DEFAULT, spellcheck: "false" });
  const nameBox = el("label", { class: "span2" }, "결과 이름 규칙(원본을 그대로 둘 때)", nameT);
  const nameNote = el("p", { class: "muted field-note span2 re-name-note" });
  const note = el("p", { class: "muted field-note span2" });
  const save = el("button", { class: "btn primary", type: "submit", text: "저장" });
  const adv = reCustomSection(c, () => ({ codec: codec.value, method: method.value, device: device.value || "", quality: quality.value,
    speed: speed.value, rate: rate.value, bitrate: bitrate.value }));

  function fillMethods(keepValue) {
    const seen = new Map();
    for (const r of reCaps.rows.filter((x) => x.codec === codec.value)) { const cur = seen.get(r.method); if (!cur || (cur.state !== "ok" && r.state === "ok")) seen.set(r.method, r); }
    method.replaceChildren(...[...seen.values()].map((r) => el("option", { value: r.method, text: `${r.method_label} — ${RE_STATE[r.state]}` })));
    const firstOk = [...seen.values()].find((r) => r.state === "ok");
    if (keepValue && seen.has(keepValue)) method.value = keepValue; else if (firstOk) method.value = firstOk.method;
    fillDevices(keepValue ? (c.device || "") : null);
  }
  function fillDevices(keepValue) {
    const rows = reCaps.rows.filter((r) => r.codec === codec.value && r.method === method.value);
    device.replaceChildren(...rows.map((r) => el("option", { value: r.device || "", text: `${r.device_label || "-"} — ${RE_STATE[r.state]}` })));
    if (keepValue != null && rows.some((r) => (r.device || "") === keepValue)) device.value = keepValue;
    device.disabled = method.value === "software";
    fillRates(keepValue != null ? c.rate : null);
  }
  function fillRates(keepValue) {
    const r = current();
    const rates = r && r.rates ? r.rates : [];
    rate.replaceChildren(...rates.map((x) => el("option", { value: x.rate, text: `${x.label}${x.ok ? "" : " — 시험 실패"}` })));
    if (keepValue && rates.some((x) => x.rate === keepValue)) rate.value = keepValue;
    else if (r && r.default_rate) rate.value = r.default_rate;
    explain();
  }
  function current() { return reCaps.rows.find((r) => r.codec === codec.value && r.method === method.value && (r.device || "") === device.value); }
  function explain() {
    const r = current();
    const rr = r && r.rates ? r.rates.find((x) => x.rate === rate.value) : null;
    const usesBitrate = ["vbr", "cbr"].includes(rate.value);
    qualityBox.hidden = usesBitrate; bitrateBox.hidden = !usesBitrate;
    const noSpeed = Boolean(r) && r.speed_ok === false;
    speed.disabled = noSpeed;
    speed.title = noSpeed ? "이 방식은 속도를 정할 수 없어 드라이버 기본값으로 인코딩합니다" : "";
    rateNote.textContent = (RE_RATE_HELP[rate.value] || "") + (rr && !rr.ok ? ` 이 서버에서는 시험 인코딩을 통과하지 못했습니다: ${rr.detail}` : "");
    whileNote.textContent = whileRec.value === "pause" ? "녹화를 잡은 때부터 마무리가 끝날 때까지 인코딩을 멈춰 두었다가 잇습니다."
      : "녹화·마무리 중에도 계속합니다. 작업기의 CPU 몫은 compose 설정(cpu_shares)으로 낮춰 두었지만 디스크는 녹화와 같이 씁니다. 녹화가 밀릴 수 있습니다.";
    const keepIt = keep.value === "1";
    nameBox.hidden = !keepIt;
    const t = nameT.value.trim();
    const tBad = !t.includes("{name}") ? "{name}이 있어야 합니다" : !t.replace("{name}", "").trim() ? "원본 이름과 같아집니다. {name} 앞뒤에 무언가를 붙이세요"
      : /[/\\]/.test(t) ? "/ \\ 는 쓸 수 없습니다" : t.startsWith(".") ? ".으로 시작하면 숨김 파일이 됩니다" : "";
    const sample = "[2026-11-29 23h53m15s] 방송 제목 1080p60.mp4";
    nameNote.textContent = keepIt
      ? (tBad ? `규칙이 틀립니다: ${tBad}` : `예: ${reSideName({ name_template: t }, sample, codec.value, container.value)} · {name}=원본 이름(확장자 뺌), {codec}=코덱. 같은 이름의 파일이 있으면 작업을 넣지 않습니다.`)
      : `검증을 통과하면 원본을 지우고 결과가 원본 이름을 잇습니다(예: ${reFinalName(sample, container.value)}). 검사를 다 하지 못하면 원본을 남기고 결과는 ${reSideName({ name_template: t }, sample, codec.value, container.value)}로 둡니다.`;
    nameNote.classList.toggle("bad-text", keepIt && Boolean(tBad));
    save.disabled = !r || r.state !== "ok" || (rr && !rr.ok) || (keepIt && Boolean(tBad));
    note.textContent = !r ? "" : r.state === "ok"
      ? `인코더 ${r.encoder}. 결과를 끝까지 풀어 확인한 뒤에만 완료로 봅니다.`
        + (noSpeed ? " 이 방식은 속도를 정할 수 없어 드라이버 기본값으로 인코딩합니다." : "")
        + (keep.value === "0" ? " 검증을 통과하면 원본을 지웁니다. 되돌릴 수 없습니다." : "")
        + (Number(minSaving.value) > 0 ? ` 결과가 원본보다 ${Number(minSaving.value)}% 이상 작지 않으면 원본을 지우지 않고 로그에 경고합니다.` : "")
      : r.state === "mock" ? "모의 항목은 장치 선택 화면을 보이기 위한 것이라 쓸 수 없습니다." : `이 조합은 이 서버에서 쓸 수 없습니다: ${r.detail}`;
  }
  codec.addEventListener("change", () => { quality.value = codec.value === "h264" ? "23" : "26"; fillMethods(null); });
  method.addEventListener("change", () => fillDevices(null));
  device.addEventListener("change", () => fillRates(rate.value)); keep.addEventListener("change", explain);
  container.addEventListener("change", explain); nameT.addEventListener("input", explain);
  rate.addEventListener("change", explain); whileRec.addEventListener("change", explain); minSaving.addEventListener("input", explain);
  form.addEventListener("input", () => { reFormDirty = true; });
  form.addEventListener("change", () => { reFormDirty = true; });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const saved = await act(() => api("PUT", "/api/reencode/config", { enabled: enabled.checked, codec: codec.value, method: method.value,
      device: device.value || null, speed: speed.value, quality: Number(quality.value), rate: rate.value, bitrate: Number(bitrate.value),
      while_recording: whileRec.value, keep_original: keep.value === "1", min_saving: Number(minSaving.value), container: container.value, name_template: nameT.value.trim(),
      ...adv.values() }), "후처리 설정을 저장했습니다");
    if (saved) { reConfig = saved; reFormDirty = false; reRender(); }
  });
  form.append(...[el("h2", { text: "자동 후처리" }),
    el("label", { class: "check" }, enabled, "녹화 마무리가 끝나면 아래 설정으로 바로 후처리"),
    el("h2", { text: "변환" }),
    el("div", { class: "grid re-conv-grid" },
      el("label", {}, "바꿀 코덱", codec), el("label", {}, "인코딩 방식", method),
      el("label", {}, "가속 장치", device), el("label", {}, "속도", speed),
      el("label", {}, "품질 방식", rate), qualityBox, bitrateBox, rateNote,
      el("label", {}, "파일 형식", container), el("label", {}, "원본", keep), minBox, nameBox, nameNote,
      el("label", {}, "녹화·마무리 중일 때", whileRec), whileNote, note),
    reCaps.rows.length ? null : el("p", { class: "bad-text field-note", text: "작업기가 인코더 목록을 아직 보내지 않아 설정을 저장할 수 없습니다. 아래 '작업기와 인코더'를 확인하세요." }),
    el("p", { class: "muted field-note", text: "한 번에 한 파일만 처리합니다. 파일 탭에서 영상을 오른쪽 클릭해 '다른 설정으로 후처리…'를 고르면 그 작업에만 다른 설정을 쓸 수 있습니다." }),
    adv.node, reCapsPanel(),
    el("div", { class: "row end form-actions" }, save)].filter(Boolean));
  fillMethods(c.method);
  return form;
}

// ---- 고급: 직접 적은 FFmpeg 인자 ----
// ---- 고급: 직접 적은 FFmpeg 인자 ----
// 서버 환경변수가 허용할 때만 칸이 열린다. 검사·실행은 서버가 한다(셸 없음, 허용 목록)
const RE_RISKS = [
  "적은 인자는 셸을 거치지 않고 FFmpeg에 그대로 넘어갑니다. 파이프(|)·리다이렉트(>)·여러 명령(;)은 쓸 수 없습니다.",
  "허용 목록에 있는 옵션과 필터만 받습니다. 입력·출력 파일은 {input}·{output}으로만 적고, 다른 파일 경로·주소·추가 입력·출력은 거부합니다.",
  "녹화기와 작업기 둘 다 허용해야 실행합니다(REENCODE_ALLOW_CUSTOM=1, 작업기의 REENCODE_WORKER_ALLOW_CUSTOM=1). 작업기는 실행 직전에 인자를 다시 검사합니다.",
  "문법이 맞아도 결과가 좋다는 뜻은 아닙니다. 무거운 설정은 CPU·GPU를 오래 차지하고, 잘못된 설정은 쓸 수 없는 파일을 만듭니다. 녹화·마무리 중 동작은 위의 '녹화·마무리 중일 때' 설정을 따릅니다.",
  "결과는 끝까지 풀어 길이·프레임 수·원본과 닮은 정도를 검사합니다. 해상도나 프레임레이트를 바꾸면 이 검사에 걸려 결과가 .failed로 남습니다.",
  "검사 하나라도 하지 못하면(예: 결과 코덱을 미리 알 수 없는 인코더) 원본 삭제 설정과 관계없이 원본을 남깁니다.",
  "관리자 계정으로 로그인한 사람은 누구나 이 인자를 바꿀 수 있습니다. 관리자 비밀번호와 로그인 관리가 이 기능의 보호막입니다.",
  "VAAPI의 HEVC는 화면 선택지일 때만 hvc1로 다시 담습니다. 직접 적은 인자로는 다시 담지 않습니다.",
];

function reCustomSection(c, gui) {
  const title = el("summary", { text: "고급: FFmpeg 인자 직접 적기" });
  if (!c.custom_allowed) {
    return { node: el("details", { class: "re-adv" }, title,
      el("p", { class: "muted field-note", text: "녹화기의 REENCODE_ALLOW_CUSTOM=1과 작업기의 REENCODE_WORKER_ALLOW_CUSTOM=1이 모두 있을 때만 쓸 수 있습니다. 지금은 꺼져 있습니다." })),
      values: () => ({}) };
  }
  const on = el("input", { name: "custom_enabled", type: "checkbox" }); on.checked = Boolean(c.custom_enabled);
  const line = el("input", { name: "custom_args", spellcheck: "false", autocomplete: "off", class: "re-args" });
  line.value = c.custom_args || "";
  const result = el("p", { class: "field-note re-check" });
  const fill = el("button", { class: "btn", type: "button", text: "지금 고른 설정으로 채우기" });
  const check = el("button", { class: "btn", type: "button", text: "문법 검사" });
  async function doCheck() {
    if (!line.value.trim()) { result.textContent = ""; return; }
    const res = await api("POST", "/api/reencode/custom/check", { args: line.value }).catch((e) => ({ ok: false, error: e.message }));
    result.classList.toggle("bad-text", !res.ok);
    result.textContent = res.ok ? `문법 통과. 실행할 명령: ${res.command}` : `거부: ${res.error}`;
  }
  fill.addEventListener("click", async () => {
    const res = await act(() => api("GET", `/api/reencode/custom/template?${new URLSearchParams(gui())}`));
    if (res) { line.value = res.args; doCheck(); }
  });
  check.addEventListener("click", doCheck);
  if (line.value) doCheck();
  return {
    node: el("details", { class: "re-adv", open: Boolean(c.custom_enabled) }, title,
      el("p", { class: "muted field-note", text: "화면의 선택지 대신 FFmpeg 인자를 한 줄로 적습니다. 입력은 -i {input}, 출력은 맨 끝의 {output}입니다. 출력 형식(MP4)·덮어쓰지 않기·진행률·로그 수준은 앱이 붙입니다." }),
      el("label", { class: "check" }, on, "직접 적은 인자로 인코딩(위의 코덱·방식·장치·속도·품질 대신 씀)"),
      el("label", { class: "re-wide" }, "FFmpeg 인자 한 줄", line),
      el("div", { class: "row" }, fill, check), result,
      el("details", { class: "re-risk" }, el("summary", { text: "이 기능의 위험" }), el("ul", { class: "small" }, ...RE_RISKS.map((t) => el("li", { text: t }))))),
    values: () => ({ custom_enabled: on.checked, custom_args: line.value }),
  };
}

// ---- 작업기와 인코더(설정 안에서 접음) ----
function reCapsPanel() {
  const body = el("tbody");
  const order = { ok: 0, mock: 1, failed: 2, missing: 3 };
  for (const r of [...reCaps.rows].sort((a, b) => order[a.state] - order[b.state])) {
    body.append(el("tr", {}, el("td", { text: r.codec_label }), el("td", { text: r.method_label }), el("td", { text: r.device_label || "-" }),
      el("td", {}, el("code", { text: r.encoder })), el("td", {}, el("span", { class: `st ${r.state}`, text: RE_STATE[r.state] })),
      el("td", { class: "small muted", text: r.detail || "" })));
  }
  const ok = reCaps.rows.filter((r) => r.state === "ok").length;
  const refresh = el("button", { class: "btn", type: "button", text: "다시 찾기" });
  const w = reCaps.worker || {};
  refresh.disabled = w.state !== "ok" || w.rescan_pending || w.discovering;
  refresh.addEventListener("click", async () => {
    reCaps = await act(() => api("GET", "/api/reencode/caps?refresh=true"), "작업기에 다시 찾기를 요청했습니다. 끝나면 이 화면을 다시 열어 보세요") || reCaps; reRender();
  });
  const when = reCaps.checked_at ? formatWhen(reCaps.checked_at * 1000) : "아직 없음";
  return el("details", { class: "re-adv" }, el("summary", {}, "작업기와 인코더 ", el("span", { class: "muted", text: `— ${reWorkerText(w)} · 쓸 수 있는 조합 ${ok}개` })),
    el("p", { class: "muted field-note", text: reCaps.rows.length
      ? `작업기가 인코더마다 장치별로 짧은 시험 인코딩을 해서 통과한 것만 쓸 수 있다고 표시합니다. 쓸 수 있는 조합 ${ok}개, CPU ${reCaps.cpu_count}코어, 찾은 가속 장치 ${reCaps.devices.filter((d) => !d.id.startsWith("mock:")).length}개. 마지막으로 찾은 때 ${when}.`
      : "작업기가 인코더 목록을 아직 보내지 않았습니다. 작업기가 처음 뜰 때 시험 인코딩을 하므로 1~2분 걸릴 수 있습니다." }),
    w.rescan_pending || w.discovering ? el("p", { class: "muted field-note", text: "작업기가 인코더를 다시 찾는 중입니다." }) : null,
    el("details", {}, el("summary", { text: `조합 ${reCaps.rows.length}개 모두 보기` }),
      el("div", { class: "re-scroll" }, el("table", { class: "re" }, el("thead", {}, el("tr", {}, ...["코덱", "방식", "장치", "인코더", "상태", "시험 결과"].map((t) => el("th", { text: t })))), body))),
    el("div", { class: "row" }, refresh));
}

// ---- 작업기 상태 글자 ----
function reWorkerText(w) {
  if (!w) return "";
  const facts = [RE_WORKER[w.state] || w.state];
  if (w.state === "ok" || w.state === "stale") {
    if (w.stop === "stopped") facts.push("정지됨");
    else if (w.stop === "requested") facts.push("정지 요청을 보냄(작업기 확인 기다림)");
    else if (w.stop === "resuming") facts.push("다시 시작 중");
    else if (w.user_paused) facts.push("일시정지됨");
    else if (w.paused) facts.push(`멈춤: ${w.pause_reason}`);
    else if (w.running) facts.push("처리 중");
    // 처음 뜰 때·다시 찾을 때의 시험 인코딩. 첫 시험이 끝나기 전에는 녹화기에 인코더 목록이 없어 작업을 넣을 수 없다(쉬는 중으로 보이지 않게)
    else if (w.discovering) facts.push("인코더 시험 중");
    else facts.push("쉬는 중");
    if (w.cpu_weight) facts.push(`CPU 가중치 ${w.cpu_weight}`);
  } else if (w.stop === "requested") facts.push("정지 요청이 남아 있음");
  return facts.join(" · ");
}

// ---- 설정 > 후처리(간추림: 자동 후처리·변환·고급·작업기). 작업 목록과 지금 처리는 파일 탭에 있다 ----
let reCaps = null, reConfig = null, reLoaded = false, reLoadSeq = 0, reFormDirty = false;

function reUpdateNowLine() {
  const root = $("postprocess-root");
  if (!root) return;
  const go = el("button", { class: "linklike", type: "button", text: "파일 탭" });
  go.addEventListener("click", () => show("files"));
  const line = reNowLine(go), old = root.querySelector(".re-nowline");
  if (old && line) old.replaceWith(line);
  else if (old) old.remove();
  else if (line) root.prepend(line);
}

function reRender() {
  const root = $("postprocess-root");
  if (!root || !reCaps || !reConfig) return;
  const go = el("button", { class: "linklike", type: "button", text: "파일 탭" });
  go.addEventListener("click", () => show("files"));
  root.replaceChildren(...[
    reCaps.worker && reCaps.worker.state === "unconfigured"
      ? el("div", { class: "panel re-banner" }, el("strong", { text: "작업기 설정이 없습니다" }), el("span", { text: ` — ${reCaps.worker.detail}. compose에 작업기 컨테이너와 작업 폴더를 넣어야 쓸 수 있습니다.` })) : null,
    reNowLine(go),
    el("p", { class: "muted re-moved" }, "작업 목록과 지금 처리, 이미 있는 녹화본 처리는 ", go.cloneNode(true), "에 있습니다(파일을 오른쪽 클릭 → 후처리). 여기에는 설정만 둡니다."),
    reConfigPanel()].filter(Boolean));
  root.querySelectorAll(".re-moved .linklike").forEach((b) => b.addEventListener("click", () => show("files")));
}

// 설정 화면 위쪽 한 줄: 작업기가 지금 무엇을 하는지(일시정지·취소는 파일 탭에서)
let reWorkerNow = null;
function reNowLine(go) {
  const w = reWorkerNow;
  if (!w || w.state === "unconfigured") return null;
  const c = w.current;
  let text;
  if (c) {
    const st = RE_JOB[c.state] || c.state;
    text = `지금 ${reName(c.source)} → ${reName(c.output)} (${c.codec === "custom" ? "직접 인자" : (c.codec || "?").toUpperCase()}, ${c.encoder || "?"}) · ${st} ${Math.round((c.progress || 0) * 100)}%`
      + (c.eta != null && c.state === "running" ? ` · 남은 시간 ${reDur(c.eta)}` : "") + (w.waiting > 0 ? ` · 기다리는 작업 ${w.waiting}개` : "");
  } else text = w.waiting > 0 ? `기다리는 작업 ${w.waiting}개` : "지금 처리하는 작업이 없습니다";
  if (w.user_paused) text += " · 일시정지됨";
  return el("div", { class: "panel re-nowline" }, el("span", { text: `${text}. ` }),
    c || w.waiting > 0 ? el("span", { class: "muted" }, "일시정지·취소는 ", go, "에서 합니다.") : null);
}

async function reLoad() {
  const root = $("postprocess-root");
  if (!root) return;
  const seq = ++reLoadSeq;
  reLoadLeftovers();
  if (!reLoaded) root.replaceChildren(el("div", { class: "panel" }, el("p", { class: "muted", text: "불러오는 중입니다…" })));
  if (reLoaded && reFormDirty) {
    const now = await api("GET", "/api/reencode/worker").catch(() => null);
    if (seq !== reLoadSeq || !now) return;
    reWorkerNow = now;
    reUpdateNowLine();
    return;
  }
  const [caps, cfg, now] = await Promise.all([act(() => api("GET", "/api/reencode/caps")), act(() => api("GET", "/api/reencode/config")),
    api("GET", "/api/reencode/worker").catch(() => null)]);
  if (seq !== reLoadSeq || !caps || !cfg) return;
  reWorkerNow = now;
  reCaps = caps; reConfig = cfg; reCfgCache = cfg;
  reLoaded = true;
  if (reFormDirty) { reUpdateNowLine(); return; } // 읽는 동안 고친 입력은 덮지 않는다
  reRender();
}

// 설정 화면의 하위 탭으로 등록한다. 이 탭의 값은 공통 설정 API가 아니라 확장의 자기 API로 저장하므로,
// 뼈대가 요구하는 폼은 빈 것(postprocess-form)을 두고 바뀐 값이 없다고 답한다
registerSettingsPart("postprocess", {
  form: "postprocess-form",
  values: () => ({}),
  fill: () => {},
  enter: reLoad,
  load: () => { if (settingsPart === "postprocess") reLoad(); },
});

// 설정 > 후처리가 열려 있을 때만 3초마다 작업기 상태 줄을 갱신한다
(function reWatch() {
  const panel = $("spanel-postprocess");
  if (!panel) return;
  if (!panel.hidden && currentView === "settings") reLoad();
  setInterval(async () => {
    if (currentView !== "settings" || panel.hidden || document.hidden || !reLoaded) return;
    const now = await api("GET", "/api/reencode/worker").catch(() => null);
    if (!now || currentView !== "settings" || panel.hidden) return;
    reWorkerNow = now;
    reUpdateNowLine();
  }, 3000);
})();

// ---- 허브의 남은 결과 ----
let reLeftoversRead = 0;
let reLeftoverDeleting = false;

async function reLoadLeftovers(error = "") {
  const box = document.querySelector("#re-leftovers"); // 허브의 문서에만 있다
  if (!box) return;
  const read = ++reLeftoversRead;
  let data;
  try {
    data = await api("GET", "/api/reencode/leftovers");
  } catch (e) { error ||= e.message; }
  if (read !== reLeftoversRead) return;

  const note = document.querySelector("#re-leftovers-error");
  note.textContent = error;
  note.hidden = !error;
  const items = data?.items || [];
  box.querySelector("#re-leftovers-truncated").hidden = !data?.truncated;
  box.querySelector("#re-leftovers-list").hidden = items.length === 0;
  box.querySelector("#re-leftovers-body").replaceChildren(...items.map(reLeftoverRow));
  box.hidden = items.length === 0 && !data?.truncated;
}

function reLeftoverRow(item) {
  const row = el("tr", {},
    el("td", { text: item.name }),
    el("td", { text: item.platform || "허브" }),
    el("td", { class: "num", text: bytes(item.size) }),
    el("td", { text: formatWhen(item.mtime * 1000) }),
  );
  if (item.deletable) {
    const button = el("button", { class: "btn small danger", type: "button", text: "지우기" });
    button.addEventListener("click", () => reDeleteLeftover(item, row, button));
    row.append(el("td", {}, button));
  } else {
    row.append(el("td", { class: "muted", text: item.reason }));
  }
  return row;
}

async function reDeleteLeftover(item, row, button) {
  if (reLeftoverDeleting) return;
  const ok = await inlineConfirm(row, `${item.name} 파일을 지울까요? 되돌릴 수 없습니다.`, "지우기",
    { danger: true, trigger: button });
  if (!ok || reLeftoverDeleting || !row.isConnected) return;
  reLeftoverDeleting = true;
  const { kind, platform, name, stamp } = item;
  let error = "";
  try {
    await api("POST", "/api/reencode/leftovers/delete", { kind, platform, name, stamp });
  } catch (e) { error = e.message; }
  try {
    await reLoadLeftovers(error);
  } finally {
    reLeftoverDeleting = false;
  }
}

// ==== 파일 탭 ====
// 위쪽 요약 카드(작업기·지금 처리·작업 목록), 영상 열, 행 꼬리표, 오른쪽 클릭 메뉴의 "후처리…"·"후처리 취소".
// 중심부의 window.lrFiles 자리에 붙는다. 파일 관리자가 꺼져 있어도 요약 카드는 보인다
const RE_ACTIVE = ["queued", "waiting", "running", "paused", "verifying"];
const RE_MAKING = ["running", "paused", "verifying"];
let reJobsData = null, reJobsSig = "", reActiveSig = null, reListOpen = false, reCfgCache = null, reFilesTimer = null, reProbeGen = 0;
const reCmdOpen = new Set();
const reLive = new Map(); // 작업 번호 → [{ bar, facts }] (진행률만 바뀔 때 그 자리만 고친다)

function reAnn(e) { return (e && e.ext && e.ext.reencode) || null; }
function reName(p) { return String(p || "").split("/").pop(); }
function reTag(kind, text, title) { return el("span", { class: `re-st ${kind}`, text, title: title || null }); }
function reActiveJobs() { return reJobsData ? reJobsData.jobs.filter((j) => RE_ACTIVE.includes(j.state)) : []; }
function reJobFor(src) { return reJobsData && src ? reJobsData.jobs.find((j) => j.source === src) || null : null; } // 목록은 최근 것이 앞
function reActiveFor(e) {
  const a = reAnn(e);
  if (!a || a.kind !== "video") return null;
  const j = reJobFor(a.src);
  return j && RE_ACTIVE.includes(j.state) ? j : null;
}
function reAhead(job) { return reActiveJobs().filter((j) => j.id < job.id).length; } // 작업기는 번호 순으로 하나씩 한다
function reRunnable(items) { return items.filter((e) => { const a = reAnn(e); return a && a.kind === "video" && a.ok && !reActiveFor(e); }); }
function reVideoText(v) {
  if (!v || !v.codec) return "";
  return `${v.codec.toUpperCase()} ${v.height ? `${v.height}p` : ""}${v.fps ? Math.round(v.fps) : ""} · ${reDur(v.duration)}`;
}
function reHow(c) {
  if (!c) return "";
  const q = ["vbr", "cbr"].includes(c.rate) ? `${(c.rate || "").toUpperCase()} ${c.bitrate}kbps` : `${(c.rate || "CRF").toUpperCase()} ${c.quality}`;
  return `${(c.codec || "").toUpperCase()} · ${c.method} · ${q} · ${{ fast: "빠르게", balanced: "균형", quality: "느리게" }[c.speed] || c.speed} · ${(c.container || "mp4").toUpperCase()}`;
}
function reUserPaused() { return Boolean(reJobsData && reJobsData.user_paused); }
// 멈춘 까닭. 사용자 일시정지는 녹화기가 알고 있으므로 작업기가 적은 글(옛 작업기는 "녹화·마무리 중")보다 먼저다
function rePauseText(j) {
  if (j.state !== "paused") return "";
  if (reUserPaused()) return "일시정지했습니다. '이어서 하기'를 누르면 멈춘 곳부터 합니다";
  return j.detail || "녹화·마무리가 끝나면 이어서 합니다";
}
function reJobFacts(j) {
  const pct = Math.round((j.progress || 0) * 100);
  const facts = [];
  if (j.state === "running") facts.push(`${pct}%`, j.fps ? `${Math.round(j.fps)}fps` : "", j.speed_x ? `실시간의 ${j.speed_x}배` : "", j.eta != null ? `남은 시간 ${reDur(j.eta)}` : "");
  if (j.state === "paused") facts.push(`${pct}%에서 멈춤`); // 멈춘 동안 속도·남은 시간은 바뀌지 않으므로 보이지 않는다
  if (j.state === "verifying") facts.push("인코딩은 끝났고 결과를 끝까지 풀어 원본과 견주는 중입니다");
  if (j.encode_seconds != null && j.state === "done") facts.push(`인코딩 ${reDur(j.encode_seconds)}`, j.source_info.duration && j.encode_seconds ? `실시간의 ${(j.source_info.duration / j.encode_seconds).toFixed(1)}배` : "");
  if (j.output_bytes) facts.push(`${bytes(j.source_bytes)} → ${bytes(j.output_bytes)} (${Math.round(100 * j.output_bytes / j.source_bytes)}%)`);
  return facts.filter(Boolean).join(" · ");
}
function reKeepLive(j, bar, facts) {
  if (!reLive.has(j.id)) reLive.set(j.id, []);
  reLive.get(j.id).push({ bar, facts });
}

// 무엇을 하는 작업인지 한 줄: 원본 영상 → 바꿀 코덱, 인코더·품질·속도·형식, 자동·수동
function reConvText(j) {
  const si = j.source_info || {};
  const src = `${(si.codec || "?").toUpperCase()}${si.height ? ` ${si.height}p` : ""}${si.fps ? Math.round(si.fps) : ""}`;
  if (j.method === "custom") return `${src} → 직접 적은 인자 · 인코더 ${j.encoder || "?"} · ${(j.container || "mp4").toUpperCase()} · ${j.auto ? "자동" : "수동"}`;
  return `${src} → ${reHow(j)} · 인코더 ${j.encoder || "?"}${j.device_label ? ` (${j.device_label})` : ""} · ${j.auto ? "자동" : "수동"}${j.keep_original === false ? " · 끝나면 원본 삭제" : ""}`;
}

// ---- 요약 카드 ----
function reJobRow(j) {
  const pct = Math.round((j.progress || 0) * 100);
  const live = RE_ACTIVE.includes(j.state);
  const making = RE_MAKING.includes(j.state);
  const checks = j.verify ? el("div", { class: "small" }, ...Object.entries(j.verify.checks).map(([k, v]) => reTag(`chk ${v === null ? "missing" : v ? "ok" : "failed"}`, `${RE_CHECK[k]} ${v === null ? "확인 못 함" : v ? "통과" : "실패"}`)),
    el("span", { class: "muted", text: ` 풀린 프레임 ${j.verify.frames}/${j.verify.source_frames ?? "?"}, 길이 ${reDur(j.verify.duration)}/${reDur(j.verify.source_duration)}${j.verify.ssim ? `, 원본과 닮은 정도(SSIM) ${j.verify.ssim.map((v) => v == null ? "?" : v.toFixed(2)).join(" · ")} (기준 ${j.verify.ssim_min} 이상)` : ""}` })) : null;
  const facts = el("div", { class: "small", text: reJobFacts(j) });
  const bar = making ? reBar(pct) : null;
  if (making) reKeepLive(j, bar, facts);
  let action = null;
  if (live) {
    action = el("button", { class: "btn small", type: "button", text: "취소" });
    action.addEventListener("click", () => reCancelDialog(j));
  } else {
    action = el("button", { class: "btn small ghost", type: "button", text: "목록에서 빼기", title: "목록에서만 뺍니다. 파일은 그대로입니다" });
    action.addEventListener("click", async () => {
      if (await act(() => api("POST", `/api/reencode/jobs/${j.id}/remove`), "목록에서 뺐습니다(파일은 그대로입니다)")) reFilesPoll();
    });
  }
  const cmd = j.command ? el("details", { class: "cmd small" }, el("summary", { text: "실행한 명령" }), el("code", { text: j.command })) : null;
  if (cmd) { cmd.open = reCmdOpen.has(j.id); cmd.addEventListener("toggle", () => { if (cmd.open) reCmdOpen.add(j.id); else reCmdOpen.delete(j.id); }); }
  return el("tr", { dataset: { job: String(j.id) } },
    el("td", { class: "file" }, el("div", { text: reName(j.source) }), el("div", { class: "small muted", text: `→ ${reName(j.output)}` })),
    el("td", {}, el("div", { text: `${(j.source_info.codec || "?").toUpperCase()} → ${j.method === "custom" ? "직접 인자" : j.codec.toUpperCase()}` }),
      el("div", { class: "small muted", text: j.method === "custom"
        ? `${j.auto ? "자동" : "수동"} · 직접 적은 인자 · 인코더 ${j.encoder}${j.keep_original === false ? " · 원본 삭제(검사를 모두 마쳤을 때만)" : ""}`
        : `${j.auto ? "자동" : "수동"} · ${j.encoder} · ${j.device_label || "-"} · ${["vbr", "cbr"].includes(j.rate) ? `${(j.rate || "").toUpperCase()} ${j.bitrate}kbps` : `${(j.rate || "").toUpperCase()} ${j.quality}`} · ${j.speed}${j.keep_original === false ? " · 원본 삭제" : ""}` })),
    el("td", {}, reTag(j.state, RE_JOB[j.state] || j.state), bar),
    el("td", {}, facts, (j.state === "paused" ? rePauseText(j) : j.detail) ? el("div", { class: "small muted", text: j.state === "paused" ? rePauseText(j) : j.detail }) : null, checks, cmd),
    el("td", {}, action));
}

function reRenderCard(data) {
  const box = $("re-files");
  reLive.clear();
  const w = data.worker || {};
  const jobs = data.jobs;
  const cur = jobs.find((j) => RE_MAKING.includes(j.state));
  const n = (states) => jobs.filter((j) => states.includes(j.state)).length;
  const wait = n(["queued", "waiting"]), done = n(["done"]), failed = n(["failed"]), canceled = n(["canceled"]);
  const stopped = w.stop === "stopped" || w.stop === "requested";
  const held = Boolean(data.user_paused);
  const btn = el("button", { class: "btn small", type: "button", text: stopped ? "다시 시작" : "정지",
    title: stopped ? "작업기를 다시 시작합니다" : "작업기를 세웁니다. 만들던 파일은 지우고 다시 시작하면 처음부터 합니다" });
  btn.disabled = w.state === "unconfigured" || w.stop === "resuming";
  btn.addEventListener("click", async () => {
    if (stopped) { await act(() => api("POST", "/api/reencode/worker/resume"), "작업기를 다시 시작했습니다"); reFilesPoll(); return; }
    reStopDialog();
  });
  const hold = el("button", { class: "btn small", type: "button", text: held ? "이어서 하기" : "일시정지",
    title: held ? "멈춘 곳부터 이어서 합니다" : "지금 작업을 멈춰 둡니다. 만들던 파일은 그대로 두고, 멈춘 동안 새 작업도 시작하지 않습니다" });
  hold.disabled = w.state === "unconfigured";
  hold.addEventListener("click", async () => {
    if (held) await act(() => api("POST", "/api/reencode/unpause"), "이어서 합니다");
    else await act(() => api("POST", "/api/reencode/pause"), "일시정지했습니다. 만들던 파일은 그대로 두고 멈춘 곳부터 이어서 합니다");
    reFilesPoll();
  });
  let now;
  if (cur) {
    const bar = reBar(Math.round((cur.progress || 0) * 100));
    const facts = el("div", { class: "re-now-facts muted", text: reJobFacts(cur) });
    reKeepLive(cur, bar, facts);
    const cancel = el("button", { class: "btn small", type: "button", text: "취소", title: "이 작업만 취소합니다. 만들던 파일은 지웁니다" });
    cancel.addEventListener("click", () => reCancelDialog(cur));
    const why = rePauseText(cur);
    const cmd = cur.command ? el("details", { class: "cmd small re-now-cmd" }, el("summary", { text: "실행 중인 명령" }), el("code", { text: cur.command })) : null;
    if (cmd) { cmd.open = reCmdOpen.has(cur.id); cmd.addEventListener("toggle", () => { if (cmd.open) reCmdOpen.add(cur.id); else reCmdOpen.delete(cur.id); }); }
    now = el("div", { class: "re-now" },
      el("div", { class: "re-now-name" }, el("span", { class: "muted", text: `지금 #${cur.id} ` }), reName(cur.source),
        el("span", { class: "muted", text: ` → ${reName(cur.output)}` })),
      el("div", { class: "re-now-act" }, reTag(cur.state, RE_JOB[cur.state] || cur.state), cancel),
      el("div", { class: "re-now-conv small", text: reConvText(cur) }),
      bar, facts,
      why ? el("div", { class: "re-now-why small", text: why }) : null,
      cmd);
  } else if (held && wait) {
    now = el("p", { class: "small re-now-none re-rec", text: `일시정지 중입니다. 기다리는 작업 ${wait}개는 '이어서 하기'를 누르면 차례대로 시작합니다.` });
  } else {
    now = el("p", { class: "muted small re-now-none", text: wait ? `기다리는 작업 ${wait}개` : "지금 처리하는 작업이 없습니다. 아래 파일을 오른쪽 클릭(휴대폰은 길게 누르기·⋯)해 후처리를 넣을 수 있습니다." });
  }
  const list = el("details", { class: "re-list" });
  list.open = reListOpen;
  list.addEventListener("toggle", () => { reListOpen = list.open; });
  const finished = done + failed + canceled;
  const clear = finished ? el("button", { class: "btn small ghost", type: "button", text: `끝난 작업 ${finished}개 목록에서 빼기` }) : null;
  if (clear) clear.addEventListener("click", () => reRemoveFinishedDialog({ done, failed, canceled }));
  list.append(el("summary", {}, `대기 ${wait} · 끝남 ${done} · 실패 ${failed}${canceled ? ` · 취소 ${canceled}` : ""}`, el("span", { class: "muted", text: " — 작업 목록" })),
    jobs.length ? el("div", { class: "re-scroll" }, el("table", { class: "table re-jobtable" },
      el("thead", {}, el("tr", {}, ...["파일", "변환", "상태", "진행·결과", ""].map((t) => el("th", { text: t })))),
      el("tbody", {}, ...jobs.map(reJobRow)))) : el("p", { class: "muted small", text: "작업이 없습니다." }),
    el("div", { class: "row re-list-foot" }, el("p", { class: "muted small re-note", text:
      `완료·취소한 작업은 끝난 뒤 ${data.keep_finished_minutes || 30}분이 지나면 이 목록에서 저절로 빠지고 녹화기 로그에만 남습니다. 실패한 작업은 남겨 둡니다. '목록에서 빼기'는 기록만 지우고 파일(결과·.failed·원본)은 그대로 둡니다.` }), clear));
  box.replaceChildren(...[
    el("div", { class: "re-head" }, el("h2", { text: "후처리" }), reTag(w.state === "ok" ? (held ? "paused" : "ok") : "failed", reWorkerText(w)), el("span", { class: "grow" }), hold, btn),
    now,
    held && cur ? el("p", { class: "muted small re-note", text: "멈춘 동안에도 인코더(FFmpeg)는 쓰던 메모리를 그대로 차지합니다. 멈춘 사이 작업기 컨테이너가 다시 뜨면 만들던 파일은 지우고 그 작업을 처음부터 합니다." }) : null,
    data.recording && !held ? el("p", { class: "re-rec small", text: data.while_recording === "pause"
      ? "지금 녹화·마무리 중입니다. 인코딩은 멈춰 두었고 끝난 뒤 이어서 합니다."
      : `지금 녹화·마무리 중이지만 설정(${RE_WHILE[data.while_recording]})에 따라 인코딩을 계속합니다.` }) : null,
    list].filter(Boolean));
  box.hidden = false;
}

function reUpdateLive(data) {
  for (const j of data.jobs) {
    for (const node of reLive.get(j.id) || []) {
      if (node.bar) node.bar.fill.style.width = `${Math.round((j.progress || 0) * 100)}%`;
      if (node.facts) node.facts.textContent = reJobFacts(j);
    }
  }
}

async function reFilesPoll(full) {
  const box = $("re-files");
  if (!box) return;
  const [data, cfg] = await Promise.all([api("GET", "/api/reencode/jobs").catch(() => null),
    full || !reCfgCache ? api("GET", "/api/reencode/config").catch(() => null) : null]);
  if (cfg) reCfgCache = cfg;
  if (!data) return;
  reJobsData = data;
  const sig = JSON.stringify([data.jobs.map((j) => [j.id, j.state, j.detail, j.output_bytes, Boolean(j.command), Boolean(j.verify)]), data.worker, data.recording, data.while_recording, data.keep_finished_minutes, data.user_paused]);
  if (sig !== reJobsSig) { reJobsSig = sig; reRenderCard(data); } else reUpdateLive(data);
  // 끝나지 않은 작업이 바뀌면(새로 넣음·끝남) 파일 목록을 다시 읽는다: 잠김과 새 결과 파일이 보이게
  const active = data.jobs.filter((j) => RE_ACTIVE.includes(j.state)).map((j) => j.id).join(",");
  if (active !== reActiveSig) {
    const first = reActiveSig === null;
    reActiveSig = active;
    if (!first && !full) { window.lrFiles.refresh(); return; }
  }
  window.lrFiles.redecorate();
}

function reStartFilesTimer() {
  if (reFilesTimer) return;
  reFilesTimer = setInterval(() => { if (currentView === "files" && !document.hidden) reFilesPoll(false); }, 2000);
}

// ---- 창(취소·정지·목록에서 빼기) ----
function reCancelDialog(j) {
  const making = RE_MAKING.includes(j.state);
  return window.lrFiles.dialog({
    title: making ? "후처리 취소" : "후처리 대기 취소", ok: "작업 취소", danger: true,
    body: [el("p", { class: "fm-dfile", text: reName(j.source) }),
      el("p", { text: making
        ? `만들고 있던 결과 파일(${Math.round((j.progress || 0) * 100)}% 진행)을 지웁니다. 이어서 할 수 없고, 다시 하려면 처음부터 합니다. 원본은 그대로입니다.`
        : "아직 시작하지 않아 지울 파일은 없습니다. 대기열에서 뺍니다." })],
    onOk: async () => {
      try { await api("POST", `/api/reencode/jobs/${j.id}/cancel`); } catch (e) { return e.message; }
      toast("취소를 요청했습니다");
      reFilesPoll();
      return true;
    },
  });
}

async function reStopDialog() {
  // 지울 파일을 알리지 못하면 정지하지 않는다(실패 시 오류만 보인다)
  const w = await act(() => api("GET", "/api/reencode/worker"));
  if (!w) return;
  const lines = ["후처리 작업기를 정지합니다. 일시정지와 다릅니다."];
  if (w.current) lines.push(`지금 처리 중인 ${reName(w.current.source)}(${Math.round((w.current.progress || 0) * 100)}% 진행)의 만들던 결과 파일을 지웁니다. 이어서 할 수 없고, 다시 시작하면 처음부터 합니다. 원본은 그대로입니다.`);
  else lines.push("지금 처리 중인 작업은 없습니다. 이 창이 떠 있는 사이 시작된 작업이 있으면 그 작업의 만들던 파일을 지웁니다(원본은 그대로).");
  if (w.waiting > 0) lines.push(`기다리는 작업 ${w.waiting}개는 대기열에 그대로 남습니다.`);
  lines.push("다시 시작할 때까지 새 작업을 시작하지 않습니다.");
  window.lrFiles.dialog({
    title: "작업기 정지", ok: "정지", danger: true, body: lines.map((t) => el("p", { text: t })),
    onOk: async () => {
      try { await api("POST", "/api/reencode/worker/stop"); } catch (e) { return e.message; }
      toast("작업기 정지를 요청했습니다");
      reFilesPoll();
      return true;
    },
  });
}

function reRemoveFinishedDialog(c) {
  const parts = [c.done ? `완료 ${c.done}` : "", c.failed ? `실패 ${c.failed}` : "", c.canceled ? `취소 ${c.canceled}` : ""].filter(Boolean).join(" · ");
  window.lrFiles.dialog({
    title: "끝난 작업 목록에서 빼기", ok: "목록에서 빼기",
    body: [el("p", { text: `끝난 작업(${parts})을 목록에서 뺍니다.` }),
      el("p", { class: "muted small", text: "작업 기록은 녹화기 로그에 남습니다. 파일(결과·검증에 실패한 .failed·원본)은 그대로 둡니다. 처리 중이거나 기다리는 작업은 빼지 않습니다." })],
    onOk: async () => {
      let res;
      try { res = await api("POST", "/api/reencode/jobs/remove-finished", { states: ["done", "failed", "canceled"] }); } catch (e) { return e.message; }
      toast(`${res.removed}개를 목록에서 뺐습니다`);
      reFilesPoll();
      return true;
    },
  });
}

// ---- 후처리 창 ----
function reMedian(xs) { const s = [...xs].sort((a, b) => a - b); return s.length ? s[Math.floor(s.length / 2)] : null; }

// mode: "saved"(저장한 설정이 먼저 골라짐) · "once"(다른 설정으로: 입력 칸이 펼쳐진 채로 연다)
async function rePostDialog(items, mode) {
  if (!items.length) return;
  const [cfg, caps, jobs] = await Promise.all([act(() => api("GET", "/api/reencode/config")), act(() => api("GET", "/api/reencode/caps")),
    api("GET", "/api/reencode/jobs").catch(() => null)]);
  if (!cfg || !caps) return;
  reCfgCache = cfg;
  if (jobs) reJobsData = jobs;
  const okRows = caps.rows.filter((r) => r.state === "ok");
  const many = items.length > 1;
  const radio = (value, checked) => { const r = el("input", { type: "radio", name: "re-how", value }); r.checked = checked; return r; };
  const rSaved = radio("saved", mode !== "once"), rOnce = radio("once", mode === "once");
  const canCustom = cfg.custom_allowed && Boolean(cfg.custom_args);
  const rCustom = canCustom ? radio("custom", false) : null;
  // 이번만 직접 적는 FFmpeg 인자(녹화기·작업기가 둘 다 허용할 때만). 저장한 인자는 바꾸지 않는다
  const rArgs = cfg.custom_allowed ? radio("args", false) : null;
  const codecs = [...new Set(okRows.map((r) => r.codec))];
  const codec = reSel("codec", codecs.map((c) => [c, { hevc: "HEVC", h264: "H.264", av1: "AV1" }[c] || c]), codecs.includes(cfg.codec) ? cfg.codec : codecs[0]);
  const enc = el("select", { name: "encoder" });
  const rateSel = el("select", { name: "rate" });
  const quality = el("input", { type: "number", min: "10", max: "45", value: String(cfg.quality || 26) });
  const bitrate = el("input", { type: "number", min: "300", max: "100000", step: "100", value: String(cfg.bitrate || 6000) });
  const speed = reSel("speed", [["fast", "빠르게"], ["balanced", "균형"], ["quality", "느리게"]], cfg.speed);
  const cons = cfg.containers || ["mp4"];
  const container = reSel("container", RE_CONTAINERS.filter(([v]) => cons.includes(v)), cons.includes(cfg.container) ? cfg.container : "mp4");
  const qLabel = el("label", {}, "품질(작을수록 좋음)", quality), bLabel = el("label", {}, "비트레이트(kbps)", bitrate);
  const once = el("div", { class: "re-once" }, el("label", {}, "코덱", codec), el("label", { class: "re-wide2" }, "인코더·장치", enc),
    el("label", { class: "re-rate" }, "품질 방식", rateSel), qLabel, bLabel, el("label", {}, "속도", speed), el("label", {}, "형식", container));
  const onceNote = el("p", { class: "muted small re-once-note" });
  const rowsOf = () => okRows.filter((r) => r.codec === codec.value);
  function fillEnc(keepIdx) {
    const rows = rowsOf();
    const prev = keepIdx ? enc.value : "";
    enc.replaceChildren(...rows.map((r) => el("option", { value: String(okRows.indexOf(r)), text: `${r.method_label}${r.device_label ? ` · ${r.device_label}` : ""} (${r.encoder})` })));
    const pref = rows.find((r) => r.method === cfg.method && (r.device || null) === (cfg.device || null)) || rows[0];
    enc.value = prev && rows.some((r) => String(okRows.indexOf(r)) === prev) ? prev : pref ? String(okRows.indexOf(pref)) : "";
  }
  function fillRates() {
    const row = okRows[Number(enc.value)];
    const rates = row ? (row.rates || []).filter((x) => x.ok) : [];
    const prev = rateSel.value;
    rateSel.replaceChildren(...rates.map((x) => el("option", { value: x.rate, text: x.label || x.rate.toUpperCase() })));
    const want = rates.some((x) => x.rate === prev) ? prev : rates.some((x) => x.rate === cfg.rate) ? cfg.rate : (row && row.default_rate) || (rates[0] || {}).rate || "";
    rateSel.value = want;
    speed.disabled = Boolean(row) && row.speed_ok === false;
    speed.title = speed.disabled ? "이 방식은 속도를 정할 수 없어 드라이버 기본값으로 인코딩합니다" : "";
  }
  fillEnc(false); fillRates();
  codec.addEventListener("change", () => { fillEnc(false); fillRates(); });
  enc.addEventListener("change", fillRates);
  const args = el("textarea", { class: "re-args", rows: "3", spellcheck: "false", placeholder: "-i {input} -c:v libx265 -crf 24 -preset slow -c:a copy {output}" });
  args.value = cfg.custom_args || "";
  const argsNote = el("p", { class: "muted small re-check" });
  const fillArgs = el("button", { class: "btn small ghost", type: "button", text: "위 선택으로 채우기" });
  const checkArgs = el("button", { class: "btn small ghost", type: "button", text: "검사" });
  const argsBox = el("div", { class: "re-once re-argsbox" }, args, el("div", { class: "row" }, fillArgs, checkArgs), argsNote);
  const keep = el("input", { type: "checkbox" });
  keep.checked = cfg.keep_original === false;
  const keepWarn = el("p", { class: "small re-keepwarn" });
  const factOut = el("dd"), factEta = el("dd"), factQueue = el("dd");
  const whileText = (cfg.while_recording || "pause") === "pause" ? "멈췄다가 녹화·마무리가 끝난 뒤 이어서 합니다" : "멈추지 않고 계속합니다(작업기 CPU 몫은 낮게)";
  const w = (jobs || {}).worker || {};
  let dlg = null;

  function onceRow() { return okRows[Number(enc.value)] || null; }
  function choice() {
    if (rCustom && rCustom.checked) return { kind: "custom", codec: "custom", method: "custom", container: cfg.container || "mp4" };
    if (rArgs && rArgs.checked) return args.value.trim() ? { kind: "args", codec: "custom", method: "custom", container: cfg.container || "mp4", args: args.value.trim() } : null;
    if (rOnce.checked) {
      const row = onceRow();
      const q = Number(quality.value), br = Number(bitrate.value);
      if (!row || !rateSel.value || !(q >= 10 && q <= 45) || !(br >= 300 && br <= 100000)) return null;
      return { kind: "once", codec: row.codec, method: row.method, device: row.device || null, rate: rateSel.value, quality: q, speed: speed.value, bitrate: br, encoder: row.encoder, container: container.value };
    }
    return { kind: "saved", codec: cfg.codec, method: cfg.method, rate: cfg.rate, quality: cfg.quality, speed: cfg.speed, bitrate: cfg.bitrate, container: cfg.container || "mp4" };
  }
  // 같은 폴더에 이미 있는 이름이면 서버가 거부한다. 넣기 전에 화면에서도 알려 준다
  const here = new Set(((window.lrFiles.current() || {}).entries || []).map((x) => x.name));
  function clashOf(e, c) {
    const side = reSideName(cfg, e.name, c.codec, c.container);
    if (side !== e.name && here.has(side)) return side;
    const fin = reFinalName(e.name, c.container);
    return keep.checked && fin !== e.name && here.has(fin) ? fin : null;
  }
  function update() {
    once.hidden = !rOnce.checked;
    onceNote.hidden = !rOnce.checked;
    argsBox.hidden = !(rArgs && rArgs.checked);
    const byRate = ["vbr", "cbr"].includes(rateSel.value);
    qLabel.hidden = byRate; bLabel.hidden = !byRate;
    const c = choice();
    if (rOnce.checked) {
      const row = onceRow();
      onceNote.textContent = !row ? "쓸 수 있는 인코더가 없습니다"
        : !c ? "품질은 10~45, 비트레이트는 300~100000kbps로 적습니다"
          : `${RE_RATE_HELP[rateSel.value] || ""} 저장한 설정은 바뀌지 않습니다.`;
    }
    if (!c) { dlg.setOkEnabled(false); return; }
    const clash = items.filter((e) => clashOf(e, c));
    const pattern = `${(cfg.name_template || RE_NAME_DEFAULT).replaceAll("{codec}", c.codec).replaceAll("{name}", "<이름>")}.${c.container}`;
    factOut.textContent = (many
      ? (keep.checked ? `검증을 통과하면 각 원본 이름 그대로(.${c.container}). 그 전에는 ${pattern}` : `각 원본 옆에 ${pattern}`)
        + (clash.length ? `. ${clash.length}개는 같은 이름의 파일이 이미 있어 넣지 않습니다` : "")
      : (keep.checked ? `${reFinalName(items[0].name, c.container)} — 검증을 통과하면 원본을 지우고 이 이름으로 바꿉니다(그 전에는 ${reSideName(cfg, items[0].name, c.codec, c.container)})`
        : `${reSideName(cfg, items[0].name, c.codec, c.container)} (같은 폴더)`)
        + (clash.length ? ` — 같은 이름의 파일(${clashOf(items[0], c)})이 이미 있어 넣을 수 없습니다` : ""));
    const speeds = ((reJobsData || {}).speeds || []).filter((s) => s.codec === c.codec && s.method === c.method).map((s) => s.x).filter((x) => x > 0);
    const dur = items.reduce((t, e) => t + (((reAnn(e).video || {}).duration) || 0), 0);
    const x = reMedian(speeds);
    const unknownDur = items.some((e) => !((reAnn(e).video || {}).duration));
    factEta.textContent = !x ? "같은 코덱·방식으로 끝난 작업이 없어 아직 어림할 수 없습니다"
      : unknownDur && !dur ? "영상 길이를 아직 읽지 못했습니다"
        : `약 ${reDur(dur / x)}${unknownDur ? "(길이를 모르는 파일 빼고)" : ""} — 끝난 작업 ${speeds.length}개의 가운데 속도(실시간의 ${x.toFixed(2)}배) 기준`;
    const ahead = reActiveJobs().length;
    factQueue.textContent = (w.stop === "stopped" || w.stop === "requested") ? `작업기가 정지되어 있습니다. 다시 시작할 때까지 기다립니다(앞에 작업 ${ahead}개)`
      : w.user_paused ? `후처리를 일시정지해 두었습니다. '이어서 하기'를 누를 때까지 시작하지 않습니다(앞에 작업 ${ahead}개)`
      : ahead ? `앞에 작업 ${ahead}개가 있습니다. 차례가 되면 시작합니다` : "작업기가 쉬고 있으면 바로 시작합니다";
    keepWarn.textContent = keep.checked
      ? (many ? `검증을 모두 통과하면 고른 원본 ${items.length - clash.length}개를 모두 지웁니다. 되돌릴 수 없습니다.` : "검증을 모두 통과하면 원본을 지웁니다. 되돌릴 수 없습니다. 검사 하나라도 하지 못하면 남깁니다.")
      : (many ? `원본 ${items.length}개는 모두 그대로 둡니다.` : "원본은 그대로 둡니다.");
    keepWarn.classList.toggle("bad-text", keep.checked);
    dlg.setOkEnabled(clash.length < items.length);
  }
  const first = items[0];
  const v = reAnn(first).video;
  const p = window.lrFiles.dialog({
    title: many ? `후처리 (${items.length}개)` : "후처리", ok: many ? `${items.length}개 넣기` : "후처리 시작",
    body: [
      many ? el("details", { class: "re-many" }, el("summary", { text: `고른 영상 ${items.length}개` }), el("ul", { class: "fm-dellist" }, ...items.map((e) => el("li", { text: e.name }))))
        : el("p", { class: "fm-dfile", text: first.name }),
      many ? null : el("p", { class: "muted small", text: v ? `원본 ${reVideoText(v)} · ${bytes(first.size)}` : `원본 ${bytes(first.size)}` }),
      el("fieldset", { class: "re-choice" },
        el("legend", { class: "muted small", text: "설정" }),
        el("label", { class: "check" }, rSaved, "저장한 설정 ", el("span", { class: "muted", text: reHow(cfg) })),
        el("label", { class: "check" }, rOnce, "이번만 다른 설정으로(코덱·인코더·품질 등을 직접 고름)"), once, onceNote,
        rCustom ? el("label", { class: "check" }, rCustom, "저장한 직접 인자 ", el("span", { class: "muted re-args-short", text: cfg.custom_args.length > 60 ? `${cfg.custom_args.slice(0, 60)}…` : cfg.custom_args })) : null,
        rArgs ? el("label", { class: "check" }, rArgs, "FFmpeg 인자를 이번만 직접 적기(고급)") : null, rArgs ? argsBox : null),
      el("label", { class: "check" }, keep, many ? `검증을 통과하면 원본 지우기(고른 ${items.length}개 모두)` : "검증을 통과하면 원본 지우기"),
      keepWarn,
      el("dl", { class: "re-facts" }, el("dt", { text: "결과" }), factOut, el("dt", { text: "걸리는 시간" }), factEta,
        el("dt", { text: "차례" }), factQueue, el("dt", { text: "녹화 중이면" }), el("dd", { text: whileText }))],
    onOk: async () => {
      const c = choice();
      if (!c) return "쓸 수 있는 인코더가 없습니다";
      let ok = 0;
      const errors = [];
      for (const e of items) {
        if (clashOf(e, c)) continue;
        const body = { path: reAnn(e).src, keep_original: !keep.checked };
        if (c.kind === "custom") body.custom = true;
        if (c.kind === "args") Object.assign(body, { custom: true, custom_args: c.args });
        if (c.kind === "once") Object.assign(body, { codec: c.codec, method: c.method, device: c.device, rate: c.rate, quality: c.quality, speed: c.speed, bitrate: c.bitrate, container: c.container });
        try { await api("POST", "/api/reencode/jobs", body); ok += 1; } catch (err) { errors.push(`${e.name}: ${err.message}`); }
      }
      if (!ok) return errors[0] || "넣은 작업이 없습니다";
      toast(errors.length ? `${ok}개를 넣었습니다. ${errors.length}개는 넣지 못했습니다: ${errors[0]}` : `${ok}개를 넣었습니다`, errors.length > 0);
      reFilesPoll();
      return true;
    },
  });
  dlg = window.lrFiles.dialog.current;
  for (const x of [rSaved, rOnce, rCustom, rArgs, codec, enc, rateSel, quality, bitrate, speed, container, keep]) if (x) x.addEventListener(x.tagName === "INPUT" && x.type === "number" ? "input" : "change", update);
  args.addEventListener("input", () => { argsNote.textContent = ""; update(); });
  fillArgs.addEventListener("click", async () => {
    const row = onceRow();
    if (!row) return;
    const q = new URLSearchParams({ codec: row.codec, method: row.method, speed: speed.value, quality: String(quality.value || 26), device: row.device || "",
      rate: rateSel.value || "", bitrate: String(bitrate.value || 6000) });
    const r = await act(() => api("GET", `/api/reencode/custom/template?${q}`));
    if (r) { args.value = r.args; argsNote.textContent = ""; update(); }
  });
  checkArgs.addEventListener("click", async () => {
    const r = await act(() => api("POST", "/api/reencode/custom/check", { args: args.value }));
    if (r) argsNote.textContent = r.ok ? `통과. 실제로 돌릴 명령: ${r.command}` : `고칠 곳: ${r.error}`;
    argsNote.classList.toggle("bad-text", Boolean(r && !r.ok));
  });
  update();
  return p;
}

// ---- 파일 표에 붙이기 ----
if (window.lrFiles) {
  const F = window.lrFiles;
  F.registerColumn({ id: "re-video", label: "영상", className: "fm-wide re-video", render: (e) => {
    const a = reAnn(e);
    if (!a) return null;
    if (a.video) return reVideoText(a.video) || "정보 없음";
    return a.probing ? "읽는 중…" : "";
  } });
  F.registerDecor((e) => {
    const a = reAnn(e);
    if (!a) return null;
    // 결과 파일·"결과 있음" 표시는 두지 않는다(이름으로는 어느 원본의 결과인지 알 수 없다). 진행 중·실패한 작업만 보인다
    const tags = [];
    const j = reJobFor(a.src);
    if (j && RE_ACTIVE.includes(j.state)) {
      const pct = Math.round((j.progress || 0) * 100);
      if (j.state === "queued" || j.state === "waiting") { const n = reAhead(j); tags.push(reTag("queued", n ? `후처리 대기(앞에 ${n}개)` : "후처리 대기(다음 차례)")); }
      else if (j.state === "paused") tags.push(reTag("queued", `후처리 멈춤 ${pct}%`, rePauseText(j)));
      else if (j.state === "verifying") tags.push(reTag("running", "후처리 검증 중"));
      else { tags.push(reTag("running", `후처리 중 ${pct}%`)); if (j.eta != null) tags.push(el("span", { class: "muted small", text: `남은 약 ${reDur(j.eta)}` })); }
      if (RE_MAKING.includes(j.state)) tags.push(reBar(pct, "re-rowbar"));
      return tags;
    }
    if (a.failed) { const fj = reJobsData ? reJobsData.jobs.find((x) => x.id === a.failed) : null; if (!reJobsData || fj) tags.push(reTag("failed", "후처리 실패", fj ? fj.detail : null)); }
    if (e.locked) tags.push(reTag("queued", "녹화·마무리 중"));
    return tags;
  });
  F.registerAction({ id: "re-cancel", group: 0, order: 1, icon: "■",
    visible: (items) => items.length === 1 && Boolean(reActiveFor(items[0])),
    label: (items) => (RE_MAKING.includes(reActiveFor(items[0]).state) ? "후처리 취소" : "후처리 대기 취소"),
    sub: (items) => { const j = reActiveFor(items[0]); return RE_MAKING.includes(j.state) ? `${Math.round((j.progress || 0) * 100)}% 진행 중 · 만들던 파일은 지웁니다` : `대기 중(앞에 ${reAhead(j)}개)`; },
    run: (items) => reCancelDialog(reActiveFor(items[0])) });
  F.registerAction({ id: "re-run", group: 0, order: 2, icon: "✦",
    visible: (items) => items.some((e) => e.type === "file") && !(items.length === 1 && reActiveFor(items[0])),
    label: (items) => (items.length > 1 ? `후처리 (${reRunnable(items).length}개)` : "후처리…"),
    enabled: (items) => {
      if (reRunnable(items).length) return true;
      if (items.length > 1) return "후처리할 수 있는 영상이 없습니다";
      const a = reAnn(items[0]);
      if (!a) return "녹화 폴더 안의 영상(.mp4·.ts)만 후처리합니다";
      return a.why || "후처리할 수 없습니다";
    },
    sub: (items) => {
      if (items.length > 1) { const n = reRunnable(items).length; return `영상 ${n}개${items.length > n ? `(나머지 ${items.length - n}개는 건너뜀)` : ""}`; }
      return reCfgCache ? reHow(reCfgCache) : "";
    },
    run: (items) => rePostDialog(reRunnable(items)) });
  // 저장한 설정 말고 이번만 다른 옵션으로: 입력 칸이 펼쳐진 창을 바로 연다
  F.registerAction({ id: "re-run-once", group: 0, order: 3, icon: "✎",
    visible: (items) => items.some((e) => e.type === "file") && !(items.length === 1 && reActiveFor(items[0])),
    label: (items) => (items.length > 1 ? `다른 설정으로 후처리 (${reRunnable(items).length}개)` : "다른 설정으로 후처리…"),
    enabled: (items) => (reRunnable(items).length ? true : "후처리할 수 있는 영상이 없습니다"),
    sub: () => "코덱·인코더·품질 방식·품질을 이번만 정합니다",
    run: (items) => rePostDialog(reRunnable(items), "once") });
  F.onView(() => { reStartFilesTimer(); reFilesPoll(true); });
  // 아직 읽지 않은 영상 정보는 나눠서 묻는다(목록은 바로 보이고 영상 열이 나중에 찬다)
  F.onListed(async (ctx) => {
    const gen = ++reProbeGen;
    const want = ctx.entries.filter((e) => { const a = reAnn(e); return a && a.src && !a.video && a.kind === "video" && !e.locked && !e.symlink; });
    for (const e of want) reAnn(e).probing = true;
    if (want.length) F.redecorate();
    for (let i = 0; i < want.length; i += 20) {
      const chunk = want.slice(i, i + 20);
      const res = await api("POST", "/api/reencode/probe", { paths: chunk.map((e) => reAnn(e).src) }).catch(() => null);
      if (gen !== reProbeGen) return;
      for (const e of chunk) { const a = reAnn(e); a.probing = false; if (res && res.videos[a.src]) a.video = res.videos[a.src]; }
      F.redecorate();
    }
  });
}
