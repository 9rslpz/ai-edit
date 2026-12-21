// «Полоса сигнала»: форма громкости столбиками, линия движения, склейки и переходы, речь, биты, события звука.
// Единый IntersectionObserver + ResizeObserver с коалесцированным rAF (бюджет <= 6 мс),
// общим LRU-bitmap для miniStrip и автоочисткой GPU-буфера через onCleanup.

import { onCleanup } from "./util.js";

const C = { blue: "#4d7cff", hi: "#93b3ff", dim: "rgba(77,124,255,.17)", gray: "#707d92", cut: "rgba(231,236,244,.34)", cutWeak: "rgba(231,236,244,.18)",
            speech: "rgba(163,174,192,.55)", trans: "rgba(147,179,255,.13)", warn: "#d9a862" };

// ---- Общий планировщик для всех canvas ----
const _entries = new WeakMap();
const _dirtyQueue = new Set();
let _flushId = 0;

const _io = typeof IntersectionObserver === "function"
  ? new IntersectionObserver((list) => {
      for (const rec of list) {
        const e = _entries.get(rec.target);
        if (!e) continue;
        e.visible = rec.isIntersecting;
        if (e.visible && e.dirty) scheduleDraw(e);
      }
    }, { rootMargin: "220px 0px" })
  : null;

const _ro = typeof ResizeObserver === "function"
  ? new ResizeObserver((list) => {
      for (const rec of list) {
        const e = _entries.get(rec.target);
        if (!e) continue;
        const w = Math.round(rec.contentRect.width);
        const h = Math.round(rec.contentRect.height);
        if (w === e.w && h === e.h) continue;
        e.w = w;
        e.h = h;
        e.dirty = true;
        if (e.visible && w > 0 && h > 0) scheduleDraw(e);
      }
    })
  : null;

function scheduleDraw(entry) {
  _dirtyQueue.add(entry);
  if (_flushId) return;
  _flushId = requestAnimationFrame(flushDraws);
}

function flushDraws() {
  _flushId = 0;
  const deadline = performance.now() + 6;
  for (const e of _dirtyQueue) {
    _dirtyQueue.delete(e);
    if (!e.visible || !e.canvas.isConnected || e.w <= 0 || e.h <= 0) continue;
    e.dirty = false;
    e.draw(e.canvas, e.w, e.h);
    if (performance.now() >= deadline && _dirtyQueue.size) {
      _flushId = requestAnimationFrame(flushDraws);
      break;
    }
  }
}

// ---- Общий LRU-кэш базовых полос для мини-карточек (по mediaId) ----
const _miniBitmapCache = new Map(); // mediaId -> { key, canvas }

function getMiniBaseBitmap(mediaId, sig) {
  const sigKey = sig ? `${sig.duration}:${(sig.loudness || []).length}` : "0";
  const hit = _miniBitmapCache.get(mediaId);
  if (hit && hit.key === sigKey) {
    _miniBitmapCache.delete(mediaId);
    _miniBitmapCache.set(mediaId, hit);
    return hit.canvas;
  }
  const c = document.createElement("canvas");
  c.width = 512;
  c.height = 44;
  const ctx = c.getContext("2d");
  const lo = sig?.loudness || [];
  if (lo.length) {
    const bars = 128, mh = 36, m1 = 38;
    const grad = ctx.createLinearGradient(0, m1, 0, 2);
    grad.addColorStop(0, "rgba(77,124,255,.55)");
    grad.addColorStop(1, C.hi);
    ctx.fillStyle = grad;
    const n = lo.length;
    for (let k = 0; k < bars; k++) {
      const i0 = Math.floor((k / bars) * n);
      const i1 = Math.min(n - 1, Math.max(i0, Math.ceil(((k + 1) / bars) * n) - 1));
      let v = 0;
      for (let i = i0; i <= i1; i++) if (lo[i] > v) v = lo[i];
      const bh = Math.max(1.5, v * mh);
      const x = (k / bars) * 512;
      ctx.beginPath();
      ctx.roundRect(x + 0.5, m1 - bh, Math.max(1.5, 512 / bars - 1.2), bh, 1);
      ctx.fill();
    }
  } else {
    ctx.fillStyle = "rgba(112,125,146,.35)";
    ctx.fillRect(0, 21, 512, 1.5);
  }
  _miniBitmapCache.set(mediaId, { key: sigKey, canvas: c });
  while (_miniBitmapCache.size > 16) {
    const oldest = _miniBitmapCache.keys().next().value;
    const rem = _miniBitmapCache.get(oldest);
    _miniBitmapCache.delete(oldest);
    if (rem?.canvas) { rem.canvas.width = 0; rem.canvas.height = 0; }
  }
  return c;
}

/** Быстрая отрисовка мини-полосы в карточке поиска из общего bitmap-кэша (<0.05 мс). */
export function drawMiniStrip(canvas, mediaId, sig, o = {}) {
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (!w || !h) return;
  const rw = Math.round(w * dpr), rh = Math.round(h * dpr);
  if (canvas.width !== rw || canvas.height !== rh) { canvas.width = rw; canvas.height = rh; }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  if (!sig || !sig.duration) {
    ctx.fillStyle = "rgba(112,125,146,.35)";
    ctx.fillRect(0, h / 2 - 0.5, w, 1);
    return;
  }

  const dur = sig.duration;
  const t0 = o.t0 ?? 0, t1 = o.t1 ?? dur, span = Math.max(t1 - t0, 1e-6);
  const base = getMiniBaseBitmap(mediaId, sig);
  // Вырезаем нужный участок [t0..t1] из общего 512px bitmap всего видео
  const sx = Math.max(0, Math.min(511, (t0 / dur) * 512));
  const sw = Math.max(1, Math.min(512 - sx, (span / dur) * 512));
  ctx.drawImage(base, sx, 0, sw, 44, 0, 0, w, h);

  const X = (t) => ((t - t0) / span) * w;
  const r = o.range;
  if (r && r.in != null && r.out != null && r.out > r.in) {
    const a = X(r.in), b = X(r.out);
    ctx.fillStyle = "rgba(77,124,255,.18)";
    ctx.fillRect(a, 0, Math.max(2, b - a), h);
    ctx.fillStyle = C.blue;
    ctx.fillRect(Math.round(a) - 1, 0, 2, h);
    ctx.fillRect(Math.round(b) - 1, 0, 2, h);
  }
  if (o.mark != null && o.mark >= t0 && o.mark <= t1) {
    ctx.fillStyle = C.hi;
    ctx.beginPath();
    ctx.arc(X(o.mark), 4, 3, 0, Math.PI * 2);
    ctx.fill();
  }
}

function renderStatic(bg, w, h, dpr, sig, shots, o) {
  bg.width = Math.max(1, Math.round(w * dpr));
  bg.height = Math.max(1, Math.round(h * dpr));
  const ctx = bg.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  if (!sig || !sig.duration) {
    ctx.fillStyle = "rgba(112,125,146,.35)";
    ctx.fillRect(0, h / 2 - 0.5, w, 1);
    return;
  }
  const t0 = o.t0 ?? 0, t1 = o.t1 ?? sig.duration, span = Math.max(t1 - t0, 1e-6);
  const X = (t) => ((t - t0) / span) * w;
  const L = { sound: [0, 15], main: [19, Math.round(h * 0.68)], speech: [Math.round(h * 0.72), Math.round(h * 0.72) + 5], beats: [Math.round(h * 0.82), h] };
  const [m0, m1] = L.main, mh = m1 - m0;

  for (const s of shots || []) {
    if (s.trans && s.trans[1] >= t0 && s.trans[0] <= t1) {
      ctx.fillStyle = C.trans;
      ctx.fillRect(X(s.trans[0]), 0, Math.max(2, X(s.trans[1]) - X(s.trans[0])), h);
    }
  }

  const lo = sig.loudness || [];
  if (lo.length) {
    const bars = Math.max(8, Math.floor(w / 3.2));
    const grad = ctx.createLinearGradient(0, m1, 0, m0);
    grad.addColorStop(0, "rgba(77,124,255,.55)");
    grad.addColorStop(1, C.hi);
    ctx.fillStyle = grad;
    const n = lo.length;
    for (let k = 0; k < bars; k++) {
      const ta = t0 + (k / bars) * span, tb = t0 + ((k + 1) / bars) * span;
      if (tb < 0 || ta > sig.duration) continue;
      const i0 = Math.max(0, Math.floor((ta / sig.duration) * n));
      const i1 = Math.min(n - 1, Math.max(i0, Math.ceil((tb / sig.duration) * n) - 1));
      let v = 0;
      for (let i = i0; i <= i1; i++) v = Math.max(v, lo[i]);
      const bh = Math.max(1.5, v * mh);
      const x = (k / bars) * w;
      ctx.beginPath();
      ctx.roundRect(x + 0.5, m1 - bh, Math.max(1.2, w / bars - 1.2), bh, 1);
      ctx.fill();
    }
  }

  const mo = sig.motion || [];
  if (mo.length) {
    ctx.beginPath();
    const n = mo.length, steps = Math.min(w, 240);
    for (let k = 0; k <= steps; k++) {
      const t = t0 + (k / steps) * span;
      const i = Math.min(n - 1, Math.max(0, Math.round((t / sig.duration) * (n - 1))));
      const y = m1 - mo[i] * mh;
      k ? ctx.lineTo((k / steps) * w, y) : ctx.moveTo(0, y);
    }
    ctx.strokeStyle = "rgba(231,236,244,.62)";
    ctx.lineWidth = 1.1;
    ctx.stroke();
  }

  ctx.font = "600 10px Manrope, sans-serif";
  ctx.textBaseline = "middle";
  for (const e of sig.events || []) {
    if (e.end < t0 || e.start > t1) continue;
    const x = X(e.start), ew = Math.max(3, X(e.end) - x);
    ctx.fillStyle = C.dim;
    ctx.beginPath();
    ctx.roundRect(x, L.sound[0], ew, 13, 4);
    ctx.fill();
    if (ew > 34) {
      ctx.fillStyle = C.hi;
      ctx.save();
      ctx.beginPath();
      ctx.rect(x, 0, ew - 2, 15);
      ctx.clip();
      ctx.fillText(e.ru, x + 5, 7.5);
      ctx.restore();
    }
  }

  ctx.fillStyle = C.speech;
  for (const [a, b] of sig.speech || []) {
    if (b < t0 || a > t1) continue;
    ctx.beginPath();
    ctx.roundRect(X(a), L.speech[0], Math.max(2, X(b) - X(a)), 5, 2.5);
    ctx.fill();
  }

  const [b0, b1] = L.beats;
  for (const [t, down] of sig.beats || []) {
    if (t < t0 || t > t1) continue;
    const x = Math.round(X(t)) + 0.5;
    ctx.strokeStyle = down ? C.hi : "rgba(112,125,146,.7)";
    ctx.lineWidth = down ? 2 : 1;
    ctx.beginPath();
    ctx.moveTo(x, down ? b0 - 4 : b0 + 3);
    ctx.lineTo(x, b1);
    ctx.stroke();
  }

  for (const s of (shots || []).slice(1)) {
    const t = s.trans ? (s.trans[0] + s.trans[1]) / 2 : s.start;
    if (t < t0 || t > t1) continue;
    const x = Math.round(X(t)) + 0.5, weak = s.agreement === "omni_only" && s.transition === "cut";
    ctx.strokeStyle = s.jump ? C.warn : weak ? C.cutWeak : C.cut;
    ctx.lineWidth = 1;
    ctx.setLineDash(weak ? [2, 3] : []);
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, h);
    ctx.stroke();
    ctx.setLineDash([]);
  }

  const r = o.range;
  if (r && r.in != null && r.out != null && r.out > r.in) {
    const a = X(r.in), b = X(r.out);
    ctx.fillStyle = "rgba(77,124,255,.16)";
    ctx.fillRect(a, 0, b - a, h);
    ctx.fillStyle = C.blue;
    ctx.fillRect(Math.round(a) - 1, 0, 2, h);
    ctx.fillRect(Math.round(b) - 1, 0, 2, h);
  }
  if (o.mark != null && o.mark >= t0 && o.mark <= t1) {
    const x = X(o.mark);
    ctx.fillStyle = C.hi;
    ctx.beginPath();
    ctx.arc(x, 4, 3, 0, Math.PI * 2);
    ctx.fill();
  }
}

/** High-res полоса сигнала в плеере. Статический слой кэшируется в _bg. */
export function drawStrip(canvas, sig, shots, o = {}) {
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (!w || !h) return;

  const rw = Math.round(w * dpr), rh = Math.round(h * dpr);
  if (canvas.width !== rw || canvas.height !== rh) {
    canvas.width = rw;
    canvas.height = rh;
  }

  const r = o.range || {};
  const sigKey = sig ? `${sig.duration}:${(sig.loudness || []).length}:${(sig.events || []).length}` : "0";
  const shotsKey = shots ? `${shots.length}:${shots[0]?.end ?? ""}` : "0";
  const key = `${rw}x${rh}:${sigKey}:${shotsKey}:${o.t0 ?? ""}:${o.t1 ?? ""}:${r.in ?? ""}:${r.out ?? ""}:${o.mark ?? ""}`;

  if (canvas._bgKey !== key) {
    canvas._bg ||= document.createElement("canvas");
    renderStatic(canvas._bg, w, h, dpr, sig, shots, o);
    canvas._bgKey = key;
  }

  const ctx = canvas.getContext("2d");
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.clearRect(0, 0, rw, rh);
  ctx.drawImage(canvas._bg, 0, 0);

  if (sig && sig.duration && o.playhead != null) {
    const t0 = o.t0 ?? 0, t1 = o.t1 ?? sig.duration, span = Math.max(t1 - t0, 1e-6);
    if (o.playhead >= t0 && o.playhead <= t1) {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const x = Math.round(((o.playhead - t0) / span) * w) + 0.5;
      ctx.strokeStyle = "#fff";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, h);
      ctx.stroke();
      ctx.fillStyle = "#fff";
      ctx.beginPath();
      ctx.moveTo(x - 4, 0);
      ctx.lineTo(x + 4, 0);
      ctx.lineTo(x, 6);
      ctx.fill();
    }
  }
}

/** Регистрирует canvas в едином модульном IO/RO пуле с автоочисткой через onCleanup. */
export function watch(canvas, draw) {
  const entry = {
    canvas,
    draw: () => draw(),
    visible: !_io,
    w: canvas.clientWidth || 0,
    h: canvas.clientHeight || 0,
    dirty: true,
  };
  _entries.set(canvas, entry);
  _io?.observe(canvas);
  _ro?.observe(canvas);
  if (entry.visible && entry.w > 0 && entry.h > 0) scheduleDraw(entry);

  const dispose = () => {
    _dirtyQueue.delete(entry);
    _io?.unobserve(canvas);
    _ro?.unobserve(canvas);
    _entries.delete(canvas);
    if (canvas._bg) {
      canvas._bg.width = 0;
      canvas._bg.height = 0;
      canvas._bg = null;
      canvas._bgKey = "";
    }
    canvas.width = 0;
    canvas.height = 0;
  };
  onCleanup(canvas, dispose);
  return dispose;
}

export const timeAt = (canvas, clientX, t0, t1) => {
  const r = canvas.getBoundingClientRect();
  return t0 + Math.min(1, Math.max(0, (clientX - r.left) / r.width)) * (t1 - t0);
};
