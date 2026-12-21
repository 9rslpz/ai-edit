// Мелкие помощники: создание элементов, форматирование времени, иконки.

const PROPS = new Set(["value", "checked", "disabled", "selected", "scrollTop", "indeterminate"]);
const _cleanups = new WeakMap();

export function onCleanup(el, fn) {
  if (!el || typeof fn !== "function") return fn;
  let set = _cleanups.get(el);
  if (!set) {
    set = new Set();
    _cleanups.set(el, set);
    el.setAttribute("data-cu", "");
  }
  set.add(fn);
  return fn;
}

export function disposeTree(root) {
  if (!root || root.nodeType !== 1) return;
  const run = (node) => {
    const set = _cleanups.get(node);
    if (!set) return;
    for (const fn of set) {
      try { fn(); } catch (e) { console.error("cleanup error", e); }
    }
    _cleanups.delete(node);
  };
  if (root.hasAttribute("data-cu")) run(root);
  for (const node of root.querySelectorAll("[data-cu]")) run(node);
}

export function removeNode(el) {
  if (!el) return;
  disposeTree(el);
  el.remove();
}

export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2).toLowerCase(), v);
    else if (PROPS.has(k)) el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  add(el, children);
  return el;
}

function add(el, children) {
  for (const c of children.flat(Infinity)) {
    if (c == null || c === false) continue;
    el.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
}

export function clear(el, ...children) {
  for (const child of el.children) disposeTree(child);
  el.replaceChildren();
  add(el, children);
  return el;
}

export function reconcileKeyed(parent, items, getKey, createEl, updateEl) {
  const existing = new Map();
  for (const child of parent.children) {
    if (child._key !== undefined) existing.set(child._key, child);
  }
  const nextKeys = new Set();
  const ordered = new Array(items.length);
  for (let i = 0; i < items.length; i++) {
    const item = items[i];
    const key = getKey(item, i);
    nextKeys.add(key);
    let el = existing.get(key);
    if (!el) {
      el = createEl(item);
      el._key = key;
    } else if (updateEl) {
      updateEl(el, item);
    }
    ordered[i] = el;
  }
  for (const [key, el] of existing) {
    if (!nextKeys.has(key)) removeNode(el);
  }
  for (let i = 0; i < ordered.length; i++) {
    const want = ordered[i];
    const cur = parent.children[i];
    if (cur !== want) parent.insertBefore(want, cur || null);
  }
}

export const $ = (sel, root = document) => root.querySelector(sel);

// ---- время ----
export function fmtT(s, digits = 2) {
  if (s == null || Number.isNaN(s)) return "–";
  const sign = s < 0 ? "-" : "";
  s = Math.abs(s);
  const m = Math.floor(s / 60);
  const sec = (s - m * 60).toFixed(digits).padStart(digits ? digits + 3 : 2, "0");
  return `${sign}${m ? m + ":" : ""}${m ? sec : sec.replace(/^0(?=\d)/, "")}`;
}
export function fmtDur(s) {
  if (s == null) return "";
  const isEn = document.documentElement.lang === "en";
  if (s < 60) return `${s < 10 ? s.toFixed(1) : Math.round(s)}${isEn ? "s" : " с"}`;
  const t = Math.round(s), h2 = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), sec = t % 60;
  return h2 ? `${h2}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
}
export function fmtBytes(n) {
  if (n == null) return "";
  const isEn = document.documentElement.lang === "en";
  const u = isEn ? ["B", "KB", "MB", "GB", "TB"] : ["Б", "КБ", "МБ", "ГБ", "ТБ"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n >= 100 || i === 0 ? Math.round(n) : n.toFixed(1)} ${u[i]}`;
}
export function plural(n, one, few, many) {
  const a = Math.abs(n) % 100, b = a % 10;
  return a > 10 && a < 20 ? many : b === 1 ? one : b > 1 && b < 5 ? few : many;
}
export const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
export const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
export const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// подсветка найденной фразы в цитате
export function highlight(text, query) {
  const frag = document.createDocumentFragment();
  const words = (query || "").toLowerCase().split(/\s+/).filter((w) => w.length > 2).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  if (!words.length) { frag.append(text); return frag; }
  const re = new RegExp(`(${words.join("|")})`, "gi");
  text.split(re).forEach((part, i) => frag.append(i % 2 ? h("mark", {}, part) : part));
  return frag;
}

// ---- иконки (24x24, обводка) ----
const P = {
  plus: '<path d="M12 5v14M5 12h14"/>', search: '<circle cx="11" cy="11" r="6.5"/><path d="m16 16 4.5 4.5"/>',
  play: '<path d="M8 5.5v13l11-6.5z" fill="currentColor" stroke="none"/>',
  pause: '<rect x="6.5" y="5" width="4" height="14" rx="1.2" fill="currentColor" stroke="none"/><rect x="13.5" y="5" width="4" height="14" rx="1.2" fill="currentColor" stroke="none"/>',
  prev: '<path d="M6.5 5.5v13M18 6 9.5 12 18 18z" fill="currentColor"/>', next: '<path d="M17.5 5.5v13M6 6l8.5 6L6 18z" fill="currentColor"/>',
  sliders: '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
  trash: '<path d="M5 7h14M10 7V5h4v2M7 7l1 12h8l1-12"/>', up: '<path d="m6 14 6-6 6 6"/>', down: '<path d="m6 10 6 6 6-6"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>', film: '<rect x="4" y="5" width="16" height="14" rx="2.5"/><path d="M9 5v14M15 5v14M4 10h5M15 10h5M4 14h5M15 14h5"/>',
  wave: '<path d="M4 12h1M7 8v8M10 5v14M13 9v6M16 7v10M19 11v2"/>', quote: '<path d="M6 17c0-4 1-6 4-8M14 17c0-4 1-6 4-8"/><path d="M6 17h4v-4H6zM14 17h4v-4h-4z" fill="currentColor"/>',
  speaker: '<path d="M5 10v4h3.5L13 18V6L8.5 10z" fill="currentColor"/><path d="M16 9c1.6 1.6 1.6 4.4 0 6M18.5 6.5c3 3 3 8 0 11"/>',
  box: '<path d="M12 3 4 7v10l8 4 8-4V7z"/><path d="M4 7l8 4 8-4M12 11v10"/>', spark: '<path d="M12 3l1.8 5.7L19.5 10l-5.7 1.8L12 17.5l-1.8-5.7L4.5 10l5.7-1.3z" fill="currentColor" stroke="none"/><path d="M19 16l.7 2.3L22 19l-2.3.7L19 22l-.7-2.3L16 19l2.3-.7z" fill="currentColor" stroke="none"/>',
  export: '<path d="M12 15V4M8 8l4-4 4 4"/><path d="M5 13v6h14v-6"/>', folder: '<path d="M3.5 7.5A1.5 1.5 0 0 1 5 6h4.5l2 2.5H19a1.5 1.5 0 0 1 1.5 1.5v7A1.5 1.5 0 0 1 19 18.5H5A1.5 1.5 0 0 1 3.5 17z"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>', warn: '<path d="M12 4 3 19h18z"/><path d="M12 10v4M12 16.8v.2"/>', err: '<circle cx="12" cy="12" r="8.5"/><path d="M12 8v5M12 15.8v.2"/>',
  scissors: '<circle cx="6.5" cy="7" r="2.5"/><circle cx="6.5" cy="17" r="2.5"/><path d="M8.5 8.5 20 18M8.5 15.5 20 6"/>', flag: '<path d="M6 21V4M6 5h11l-2.5 4L17 13H6"/>',
  refresh: '<path d="M19 12a7 7 0 1 1-2.2-5.1M19 5v4.5h-4.5"/>', chevron: '<path d="m7 10 5 5 5-5"/>', "panel-l": '<rect x="3.5" y="5" width="17" height="14" rx="2.5"/><path d="M9.5 5v14"/>',
  "panel-r": '<rect x="3.5" y="5" width="17" height="14" rx="2.5"/><path d="M14.5 5v14"/>', info: '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5M12 8v.2"/>',
  frame: '<rect x="4" y="5" width="16" height="14" rx="2.5"/><circle cx="9" cy="10" r="1.6"/><path d="m5 17 5-4.5 3 2.5 3-3 3 3.5"/>', clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  link: '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>', mute: '<path d="M5 10v4h3.5L13 18V6L8.5 10z" fill="currentColor"/><path d="m16.5 9.5 5 5M21.5 9.5l-5 5"/>',
};
export function icon(name, size = 18) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("viewBox", "0 0 24 24"); s.setAttribute("width", size); s.setAttribute("height", size);
  s.setAttribute("fill", "none"); s.setAttribute("stroke", "currentColor"); s.setAttribute("stroke-width", "1.8");
  s.setAttribute("stroke-linecap", "round"); s.setAttribute("stroke-linejoin", "round"); s.setAttribute("aria-hidden", "true");
  s.innerHTML = P[name] || "";
  return s;
}

export function meter() { return h("span", { class: "meter", "aria-hidden": "true" }, h("i"), h("i"), h("i"), h("i")); }
