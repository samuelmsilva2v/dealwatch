"use strict";

const $ = (id) => document.getElementById(id);
const REFRESH_MS = 10000;
const PAGE = 100;
const VERDICTS = {
  great: ["Ótima", "good"], good: ["Boa", "good"], ok: ["Preço de mercado", "market"], bad: ["Ruim", ""],
};
const STAGES = {
  triage: ["Descartada", ""], profile: ["Descartada", ""], duplicate: ["Repetida", ""],
  prefilter: ["Sem palavra-chave", ""], paused: ["Pausado", ""],
  limit: ["Barrada por limite", "market"], error: ["Erro", "error"],
};
const LISTS = ["keywords", "requirements", "brands_allow", "brands_block"];

let state = null;
let limit = PAGE;
let editing = null; // name of the watch in the dialog, null = new
const drawn = {}; // last data drawn per area: redrawing only on change keeps focus and scroll

// Posts are untrusted: text always goes in as text nodes, never as HTML.
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c !== null && c !== undefined && c !== false && c !== ""));
  return node;
}

const brl = (v) =>
  v === null || v === undefined ? "" : v.toLocaleString("pt-BR", {
    style: "currency", currency: "BRL", minimumFractionDigits: Number.isInteger(v) ? 0 : 2,
  });
const count = (n) => n.toLocaleString("pt-BR");
const badge = (d) => {
  const [text, tone] = (d.stage === "judge" ? VERDICTS[d.decision] : STAGES[d.stage]) || [d.stage, ""];
  return el("span", { className: `badge ${tone}`, textContent: text });
};

function when(ts, full = false) {
  const date = new Date(ts * 1000);
  const time = date.toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
  if (!full && date.toDateString() === new Date().toDateString()) return time;
  return `${date.toLocaleDateString("pt-BR", { day: "2-digit", month: "2-digit" })} ${time}`;
}

function priceRange({ min_price_brl: min, max_price_brl: max }) {
  if (min !== null && max !== null) return `${brl(min)} a ${brl(max)}`;
  if (max !== null) return `até ${brl(max)}`;
  return min !== null ? `a partir de ${brl(min)}` : "qualquer preço";
}

let toastTimer;
function toast(text, bad = false) {
  $("toast").textContent = text;
  $("toast").classList.toggle("bad", bad);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").textContent = ""; }, bad ? 8000 : 3000);
}

async function api(path, method = "GET", body) {
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body && JSON.stringify(body),
    });
  } catch {
    throw new Error("O serviço não respondeu. Confira se o dealwatch está ligado.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `Erro ${response.status} no serviço.`);
  return data;
}

function changed(area, data) {
  const json = JSON.stringify(data);
  if (drawn[area] === json) return false;
  drawn[area] = json;
  return true;
}

// Sends a change; every change answers with the new state. Returns the error text, if any.
async function send(path, method, body, done, button) {
  if (button) button.disabled = true;
  try {
    render(await api(path, method, body));
    toast(done);
    return null;
  } catch (e) {
    return e.message;
  } finally {
    if (button) button.disabled = false;
  }
}

// --- drawing ---------------------------------------------------------------------

function render(next) {
  state = next;
  const { day, limits, paused, problem } = state;
  $("status").textContent = paused ? "Pausado" : problem ? "Sem receber ofertas" : "Ativo";
  $("status").className = `badge ${paused ? "market" : problem ? "error" : "good"}`;
  $("problem").textContent = problem || "";
  $("problem").hidden = !problem;
  $("pause").textContent = paused ? "Retomar" : "Pausar";
  $("pause").disabled = false;

  if (changed("counters", [day, limits])) {
    const items = [
      ["Mensagens hoje", count(day.messages)],
      ["Avaliadas", count(day.evaluated)],
      ["Julgadas hoje", limits.judge_limit ? `${day.judged}/${limits.judge_per_day}` : count(day.judged)],
      ["Na última hora", limits.judge_limit ? `${day.judged_hour}/${limits.judge_per_hour}` : count(day.judged_hour)],
      ["Avisos", count(day.notified)],
    ];
    if (day.errors) items.push(["Erros", count(day.errors)]);
    $("counters").replaceChildren(...items.map(([name, value]) =>
      el("div", {}, el("dt", { textContent: name }), el("dd", { textContent: value }))));
  }
  if (changed("watches", state.watches)) renderWatches();
  if (changed("groups", state.groups)) renderGroups();
  if (changed("limits", limits)) {
    const f = $("limits-form").elements;
    for (const [name, value] of Object.entries(limits)) f[name].value = value;
    f.judge_limit.checked = limits.judge_limit;
    f.judge_limit.disabled = state.paid;
    $("paid-note").hidden = !state.paid;
    lockLimits();
  }
}

function lockLimits() {
  const f = $("limits-form").elements;
  f.judge_per_hour.disabled = f.judge_per_day.disabled = !f.judge_limit.checked;
}

function renderWatches() {
  $("watches").replaceChildren(...state.watches.map((w) => {
    const toggle = el("input", { type: "checkbox", className: "switch", checked: w.enabled });
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-label", `Interesse ${w.name} ligado`);
    toggle.onchange = async () => {
      const text = `${w.name}: ${toggle.checked ? "ligado" : "desligado"}`;
      const error = await send("/api/watches/enabled", "PUT", { name: w.name, enabled: toggle.checked }, text, toggle);
      if (error) {
        toggle.checked = w.enabled;
        toast(error, true);
      }
    };
    const edit = el("button", { type: "button", textContent: "Editar", onclick: () => openWatch(w) });
    edit.setAttribute("aria-label", `Editar ${w.name}`);
    return el("li", { className: w.enabled ? "" : "off" },
      el("div", { className: "grow" }, w.name, el("div", { className: "sub", textContent: priceRange(w) })),
      edit, toggle);
  }));

  const select = $("filters").elements.watch;
  const current = select.value;
  select.replaceChildren(select.options[0], ...state.watches.map((w) => new Option(w.name, w.name)));
  select.value = current;
  if (select.value !== current) { // the filtered watch was renamed or deleted
    select.value = "";
    loadDeals();
  }
}

function renderGroups() {
  const rows = state.groups.map((g) => {
    const remove = el("button", { type: "button", className: "icon", textContent: "✕" });
    remove.setAttribute("aria-label", `Remover ${g.title || g.id}`);
    remove.onclick = async () => {
      if (!confirm(`Parar de ler "${g.title || g.id}"? Sua conta continua no grupo.`)) return;
      const error = await send("/api/groups", "DELETE", { group: g.id }, "Grupo removido", remove);
      if (error) toast(error, true);
    };
    const detail = g.error ? el("div", { className: "failed", textContent: g.error })
      : g.title && el("div", { className: "sub", textContent: g.title });
    return el("li", {}, el("div", { className: "grow" }, String(g.id), detail), remove);
  });
  $("groups").replaceChildren(...(rows.length ? rows
    : [el("li", { className: "empty", textContent: "Nenhum grupo ainda." })]));
}

let dealsRequest = 0;
async function loadDeals() {
  const request = ++dealsRequest;
  const f = $("filters").elements;
  const query = new URLSearchParams({
    watch: f.watch.value, result: f.result.value, limit,
    duplicates: f.duplicates.checked ? 1 : 0, prefiltered: f.prefiltered.checked ? 1 : 0,
  });
  const data = await api(`/api/deals?${query}`).catch((e) => { toast(e.message, true); return null; });
  if (!data || request !== dealsRequest) return; // a newer filter is already loading
  $("more").hidden = !data.more;
  if (!changed("deals", data.deals)) return;
  const focused = document.activeElement?.dataset?.deal;
  $("deals").replaceChildren(...(data.deals.length ? data.deals.map(dealRow)
    : [el("li", { className: "empty", textContent: "Nenhuma oferta com estes filtros." })]));
  if (focused) document.querySelector(`[data-deal="${focused}"]`)?.focus();
}

function dealRow(d) {
  const about = [d.store, d.watch].filter(Boolean).join(" · ");
  const row = el("button", { type: "button", className: "deal", onclick: () => openDeal(d.id) },
    el("span", { className: "sub", textContent: when(d.ts) }),
    el("span", {},
      el("strong", { textContent: d.product || "(mensagem sem texto)" }),
      about && el("span", { className: "sub", textContent: ` · ${about}` }),
      el("span", { className: "reason", textContent: d.reason || "" })),
    el("span", { className: "tags" },
      d.notified && el("span", { className: "told", textContent: "Avisada" }), badge(d)),
    el("span", { className: "price", textContent: brl(d.price) }));
  row.dataset.deal = d.id;
  return el("li", {}, row);
}

// --- offer details ---------------------------------------------------------------

function block(title, ...children) {
  return el("section", {}, el("h3", { textContent: title }), ...children);
}
const list = (items) => el("ul", {}, ...items.map((t) => el("li", { textContent: `• ${t}` })));

async function openDeal(id) {
  let d;
  try {
    d = await api(`/api/deals/${id}`);
  } catch (e) {
    toast(e.message, true);
    return;
  }
  const { judge, triage } = d;
  const parts = [
    el("div", {}, badge(d), d.notified ? el("span", { className: "told", textContent: "  Avisada" }) : ""),
    el("div", {},
      d.price !== null && el("div", { className: "big", textContent: brl(d.price) }),
      el("div", { className: "sub", textContent: [d.store, d.watch, `${d.chat}, ${when(d.ts, true)}`].filter(Boolean).join(" · ") })),
  ];
  if (/^https?:\/\//i.test(d.url || "")) {
    parts.push(el("a", { href: d.url, target: "_blank", rel: "noopener noreferrer", textContent: "Abrir oferta" }));
  }
  if (judge) {
    parts.push(block(`Motivos (confiança ${Math.round(judge.confidence * 100)}%)`, list(judge.reasons)));
    if (judge.caveats.length) parts.push(block("Ressalvas", list(judge.caveats)));
    if (judge.reference_price_brl) {
      const pct = judge.savings_pct;
      const saving = pct === null ? "" : ` (${Math.abs(Math.round(pct))}% ${pct >= 0 ? "abaixo" : "acima"})`;
      parts.push(block("Preço de referência", el("p", { textContent: brl(judge.reference_price_brl) + saving })));
    }
  } else if (d.reason) {
    parts.push(block("Motivo", el("p", { textContent: d.reason })));
  }
  if (d.history.length) {
    parts.push(block("Preços nos seus grupos (últimos 30 dias)", list(d.history.map((h) =>
      `${h.day.split("-").reverse().join("/")}: ${brl(h.price)}${h.store ? ` (${h.store})` : ""}`))));
  }
  if (triage?.coupon) parts.push(block("Cupom", el("p", { textContent: triage.coupon })));
  if (triage?.specs.length) parts.push(block("Especificações", list(triage.specs)));
  parts.push(block("Mensagem original", el("p", { className: "post", textContent: d.text || "(sem texto)" })));
  $("deal-title").textContent = d.product || "Oferta";
  $("deal-body").replaceChildren(...parts);
  $("deal-dialog").showModal();
  $("deal-dialog").scrollTop = 0;
}

// --- watch form ------------------------------------------------------------------

const watchForm = $("watch-form");
let formBefore = "";
const formNow = () => JSON.stringify([...new FormData(watchForm)]);

function openWatch(w) {
  editing = w ? w.name : null;
  watchForm.reset();
  watchForm.elements.min_verdict.value = "good";
  for (const [name, value] of Object.entries(w || {})) {
    if (watchForm.elements[name]) watchForm.elements[name].value = LISTS.includes(name) ? value.join("\n") : value ?? "";
  }
  $("watch-title").textContent = w ? "Editar interesse" : "Novo interesse";
  $("delete-watch").hidden = !w;
  watchForm.querySelector(".form-error").textContent = "";
  formBefore = formNow();
  $("watch-dialog").showModal();
  $("watch-dialog").scrollTop = 0;
}

function closeDialog(dialog) {
  if (dialog.id === "watch-dialog" && formNow() !== formBefore && !confirm("Descartar o que você mudou?")) return;
  dialog.close();
}

for (const dialog of document.querySelectorAll("dialog")) {
  dialog.addEventListener("cancel", (e) => { // Esc
    e.preventDefault();
    closeDialog(dialog);
  });
  dialog.addEventListener("mousedown", (e) => {
    if (e.target === dialog && e.offsetX < 0) closeDialog(dialog); // outside, on the backdrop
  });
  for (const b of dialog.querySelectorAll("[data-close]")) b.onclick = () => closeDialog(dialog);
}

watchForm.onsubmit = async (e) => {
  e.preventDefault();
  const f = watchForm.elements;
  const lines = (name) => f[name].value.split("\n").map((s) => s.trim()).filter(Boolean);
  const number = (name) => (f[name].value === "" ? null : Number(f[name].value));
  const watch = {
    name: f.name.value.trim(),
    enabled: state.watches.find((w) => w.name === editing)?.enabled ?? true,
    description: f.description.value.trim(),
    notes: f.notes.value.trim(),
    min_verdict: f.min_verdict.value,
    min_price_brl: number("min_price_brl"),
    max_price_brl: number("max_price_brl"),
    ...Object.fromEntries(LISTS.map((name) => [name, lines(name)])),
  };
  const problem = !watch.name ? "Informe o nome."
    : !watch.keywords.length ? "Informe ao menos uma palavra-chave."
    : await send("/api/watches", "PUT", { original: editing, watch }, "Interesse salvo", e.submitter);
  watchForm.querySelector(".form-error").textContent = problem || "";
  if (!problem) $("watch-dialog").close();
};

$("delete-watch").onclick = async (e) => {
  if (!confirm(`Excluir "${editing}"? As ofertas já avaliadas continuam no histórico.`)) return;
  const error = await send("/api/watches", "DELETE", { name: editing }, "Interesse excluído", e.currentTarget);
  watchForm.querySelector(".form-error").textContent = error || "";
  if (!error) $("watch-dialog").close();
};

// --- other actions ---------------------------------------------------------------

$("new-watch").onclick = () => openWatch(null);
$("pause").onclick = async (e) => {
  const paused = !state.paused;
  const error = await send("/api/pause", "POST", { paused }, paused ? "Pausado" : "Retomado", e.currentTarget);
  if (error) toast(error, true);
};
$("group-form").onsubmit = async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  const error = await send("/api/groups", "POST", { group: form.elements.group.value }, "Grupo adicionado", e.submitter);
  if (error) toast(error, true);
  else form.reset();
};
$("limits-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.currentTarget.elements; // not FormData: it skips the disabled fields
  const body = Object.fromEntries(Object.keys(state.limits).map((k) =>
    [k, k === "judge_limit" ? f[k].checked : Number(f[k].value)]));
  const error = await send("/api/limits", "PUT", body, "Limites salvos", e.submitter);
  if (error) toast(error, true);
};
$("limits-form").elements.judge_limit.onchange = lockLimits;
$("filters").onsubmit = (e) => e.preventDefault();
$("filters").onchange = () => {
  limit = PAGE;
  loadDeals();
};
$("more").onclick = () => {
  limit += PAGE;
  loadDeals();
};

async function refresh() {
  try {
    render(await api("/api/state"));
  } catch (e) {
    $("status").textContent = "Sem conexão";
    $("status").className = "badge error";
    $("problem").textContent = e.message;
    $("problem").hidden = false;
    $("pause").disabled = true;
    return;
  }
  await loadDeals();
}
refresh();
setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
