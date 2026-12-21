// Общее состояние приложения и подписки. Простая схема: изменили поле, позвали emit(тема), подписчики перерисовали своё.

import { get, post } from "./api.js";
import { h, clear, icon } from "./util.js";

export const S = {
  media: [], byId: {},
  scope: null,            // media_id, по которому ищем; null = по всем видео
  sel: null,              // видео в плеере
  detail: {}, shots: {}, signals: {}, signalsMini: {}, shotInfo: {},
  turns: [], mode: "all",
  filters: { top_k: 12, min_prob: 0.4, min_len: 2, max_len: 12, weights: {} },
  insp: "player", sideOff: false, inspOff: false,
  plans: [], plan: null,   // plan: { id, name, plan:{...}, report }
  range: {},               // media_id -> {in, out}
  snap: { speech: true, beat: false },
  system: null, bridge: false,
};

const subs = {};
export const on = (topic, fn) => { (subs[topic] ||= new Set()).add(fn); return () => subs[topic].delete(fn); };
export const emit = (topic, ...a) => (subs[topic] || []).forEach((fn) => { try { fn(...a); } catch (e) { console.error(topic, e); } });

// ---- сохранение настроек интерфейса ----
const LS = "volumed.ui.v1";
export function loadUi() {
  try {
    const d = JSON.parse(localStorage.getItem(LS) || "{}");
    if (d.mode) S.mode = d.mode;
    if (d.filters) Object.assign(S.filters, d.filters);
    if (d.snap) Object.assign(S.snap, d.snap);
    if (typeof d.sideOff === "boolean") S.sideOff = d.sideOff;
    if (typeof d.inspOff === "boolean") S.inspOff = d.inspOff;
    if (d.insp) S.insp = d.insp;
    if (Array.isArray(d.turns)) S.turns = d.turns.filter((t) => t.status === "done");
    S.scope = d.scope || null;
  } catch { /* первый запуск или повреждённое хранилище */ }
}
export function saveUi() {
  try {
    const turns = S.turns.filter((t) => t.status === "done").slice(-10).map((t) => ({ ...t, items: (t.items || []).slice(0, 12) }));
    localStorage.setItem(LS, JSON.stringify({ mode: S.mode, filters: S.filters, snap: S.snap, sideOff: S.sideOff, inspOff: S.inspOff, insp: S.insp, scope: S.scope, turns }));
  } catch { /* хранилище недоступно: работаем без запоминания */ }
}

// ---- уведомления ----
let toastBox;
export function toast(message, kind = "info", ms = 4200, action) {
  toastBox ||= document.body.appendChild(h("div", { class: "toasts", role: "status" }));
  const el = h("div", { class: "toast" + (kind === "err" ? " err" : "") }, icon(kind === "err" ? "err" : "check", 16), h("span", {}, message),
    action && h("button", { class: "btn btn-sm btn-ghost", onClick: () => { action.fn(); el.remove(); } }, action.label));
  toastBox.append(el);
  setTimeout(() => el.remove(), kind === "err" ? Math.max(ms, 7000) : ms);
}
export const fail = (e) => toast(e?.message || String(e), "err");

// ---- библиотека ----
let pollTimer = null;
let lastMediaSig = "";
export async function refreshMedia() {
  try {
    const { items } = await get("/api/media");
    const sig = JSON.stringify(items.map((m) => [m.id, m.status, m.shots, m.exists, m.language, m.derived_bytes, (m.stale_stages || []).length, m.tags?.length, m.job && [m.job.id, m.job.status, Math.round(m.job.progress * 100)]]));
    if (sig !== lastMediaSig) {
      lastMediaSig = sig;
      S.media = items;
      S.byId = Object.fromEntries(items.map((m) => [m.id, m]));
      if (S.scope && !S.byId[S.scope]) S.scope = null;
      if (S.sel && !S.byId[S.sel]) S.sel = null;
      emit("media");
    }
  } catch (e) { console.warn(e); }
  schedulePoll();
}
function schedulePoll() {
  clearTimeout(pollTimer);
  const busy = S.media.some((m) => m.job && (m.job.status === "queued" || m.job.status === "running"));
  pollTimer = setTimeout(refreshMedia, busy ? 1500 : 12000);
}

// Гранулярный сброс кеша по доменам (по умолчанию все домены, кроме signalsMini при правке шотов)
export function invalidateMedia(id, domains = ["detail", "shots", "signals", "signalsMini", "shotInfo"]) {
  for (const d of domains) {
    if (d === "shotInfo") {
      for (const k of Object.keys(S.shotInfo)) if (k.startsWith(id + ":")) delete S.shotInfo[k];
    } else if (S[d]) {
      delete S[d][id];
    }
  }
}
export function dropCache(id) { invalidateMedia(id); }

export async function ensure(kind, id) {
  const store = S[kind];
  if (store[id]) return store[id];
  const path = {
    detail: `/api/media/${id}`,
    shots: `/api/media/${id}/shots`,
    signals: `/api/media/${id}/signals?bins=700`,
    signalsMini: `/api/media/${id}/signals/mini?bins=512`,
  }[kind];
  const data = await get(path);
  store[id] = kind === "shots" ? data.items : data;
  return store[id];
}
export async function ensureShot(id, idx) {
  const k = `${id}:${idx}`;
  return (S.shotInfo[k] ||= await get(`/api/media/${id}/shots/${idx}`));
}

export function select(id) {
  if (S.sel === id) return;
  S.sel = id;
  emit("sel");
}

// ---- монтаж ----
export async function loadPlans(selectId) {
  const { items } = await get("/api/plans");
  S.plans = items;
  if (selectId) await openPlan(selectId);
  else if (!S.plan && items.length) await openPlan(items[0].id);
  emit("plans");
}
export async function openPlan(id) {
  const p = await get(`/api/plans/${id}`);
  S.plan = { ...p, report: null };
  emit("plan");
}
export async function newPlan(name) {
  const p = await post("/api/plans", { name });
  await loadPlans(p.id);
  return p;
}
