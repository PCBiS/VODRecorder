// 조각 정리.
let fragBundles = [];
let fragBound = false;
let fragSeq = 0;
let fragLoadedScope = null;
let fragLoading = false;
const fragSel = new Set(); // key 문자열로 보관한다

function currentFragScope() {
  const sel = $("frag-scope");
  return sel ? sel.value : "merged";
}

function syncFragSel() {
  const selectable = fragBundles.filter((b) => !b.locked);
  const ready = !fragLoading && fragLoadedScope !== null;
  $("frag-all").checked = selectable.length > 0 && selectable.every((b) => fragSel.has(b.key));
  $("frag-delete-sel").disabled = !ready || fragSel.size === 0;
  $("frag-delete-all").disabled = !ready || selectable.length === 0;
}

async function loadFragmentBundles() {
  const panel = $("merge-fragments-panel");
  if (!panel || viewOnly) return;
  const seq = ++fragSeq;
  const scope = currentFragScope();
  fragLoading = true;
  syncFragSel();
  let data;
  try {
    data = await api("GET", `/api/merges/fragments?scope=${encodeURIComponent(scope)}`);
  } catch (e) {
    if (seq !== fragSeq) return;
    fragLoading = false;
    panel.hidden = true;
    syncFragSel();
    return;
  }
  if (seq !== fragSeq || scope !== currentFragScope() || (data.scope != null && data.scope !== scope)) return;
  fragLoading = false;
  fragLoadedScope = data.scope || scope;
  panel.hidden = false;
  fragBundles = data.bundles || [];
  for (const k of [...fragSel]) if (!fragBundles.some((b) => b.key === k && !b.locked)) fragSel.delete(k);
  $("frag-total").textContent = fragBundles.length ? `총 ${bytes(data.total_bytes || 0)}` : "정리할 조각이 없습니다";
  const body = $("frag-body");
  if (!fragBundles.length) {
    body.replaceChildren(el("tr", {}, el("td", { colspan: "6", class: "muted", text: "정리할 조각이 없습니다." })));
    syncFragSel();
    return;
  }
  body.replaceChildren(...fragBundles.map((b) => {
    const box = el("input", { type: "checkbox", "aria-label": `${b.bundle} 선택`, disabled: b.locked });
    box.checked = fragSel.has(b.key);
    box.addEventListener("change", () => { if (box.checked) fragSel.add(b.key); else fragSel.delete(b.key); syncFragSel(); });
    const title = b.title ? `${b.channel_name} · ${b.title}` : b.channel_name;
    const statusText = !b.recorded ? "기록 없음" : !b.output_exists ? "합본 없음" : (b.verified ? "검증 통과" : "검증 실패");
    return el("tr", { class: b.recorded ? "" : "frag-unrec" },
      el("td", { class: "check-col" }, box),
      el("td", {}, el("div", {}, title, !b.recorded ? el("span", { class: "tag split", text: " 기록 없음" }) : null),
        el("div", { class: "muted small", text: b.bundle }), b.locked ? el("span", { class: "lock", text: " 잠김" }) : null),
      el("td", { class: "num", text: `${b.fragment_count}개` }),
      el("td", { class: "num", text: bytes(b.bytes) }),
      el("td", { class: "num fm-wide", text: b.merged_at ? formatWhen(b.merged_at) : "-" }),
      el("td", { text: statusText }),
    );
  }));
  syncFragSel();
}

async function deleteFragments(payload, msgText, triggerBtn) {
  const btn = triggerBtn || $("frag-delete-sel");
  const ok = await inlineConfirm(btn.closest(".section-head") || btn.closest(".row") || btn, msgText, "삭제", {
    danger: true, trigger: btn,
  });
  if (!ok) return;
  const res = await act(() => api("POST", "/api/merges/fragments/delete", payload), (r) => `${r.deleted}개 묶음(${bytes(r.freed_bytes)})을 삭제했습니다`);
  if (res) { fragSel.clear(); loadFragmentBundles(); }
}

function bindFragmentCleanup() {
  $("frag-scope").addEventListener("change", () => { fragSel.clear(); fragLoadedScope = null; loadFragmentBundles(); });
  $("frag-refresh").addEventListener("click", loadFragmentBundles);
  $("frag-all").addEventListener("change", (e) => {
    fragSel.clear();
    if (e.target.checked) for (const b of fragBundles) if (!b.locked) fragSel.add(b.key);
    loadFragmentBundles();
  });
  $("frag-delete-sel").addEventListener("click", (ev) => {
    if (!fragSel.size || fragLoading || !fragLoadedScope) return;
    const picked = fragBundles.filter((b) => fragSel.has(b.key));
    const ids = picked.filter((b) => b.recorded && b.id != null).map((b) => b.id);
    const keys = picked.filter((b) => !b.recorded).map((b) => b.key);
    const totalBytes = picked.reduce((acc, b) => acc + (b.bytes || 0), 0);
    deleteFragments({ scope: fragLoadedScope, ids, keys },
      `고른 조각 묶음 ${picked.length}개(${bytes(totalBytes)})를 삭제할까요? 되돌릴 수 없습니다.`, ev.currentTarget);
  });
  $("frag-delete-all").addEventListener("click", (ev) => {
    if (fragLoading || !fragLoadedScope) return;
    const selectable = fragBundles.filter((b) => !b.locked);
    const totalBytes = selectable.reduce((acc, b) => acc + (b.bytes || 0), 0);
    deleteFragments({ scope: fragLoadedScope, all: true },
      `정리할 수 있는 조각 묶음 ${selectable.length}개(${bytes(totalBytes)}) 전체를 삭제할까요? 되돌릴 수 없습니다.`, ev.currentTarget);
  });
}

export function showFragmentCleanup(host) {
  const panel = $("merge-fragments-panel");
  if (!panel || viewOnly || host.hidden) return;
  if (panel.parentElement !== host) host.append(panel);
  if (!fragBound) {
    bindFragmentCleanup();
    fragBound = true;
  }
  return loadFragmentBundles();
}
