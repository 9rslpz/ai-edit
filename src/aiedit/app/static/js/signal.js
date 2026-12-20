// «Полоса сигнала»: форма громкости столбиками, линия движения, склейки и переходы, речь, биты, события звука.
// Одна функция рисует и большую полосу в плеере, и мини-версию в каждой карточке результата.

const C = { blue: "#4d7cff", hi: "#93b3ff", dim: "rgba(77,124,255,.17)", gray: "#707d92", cut: "rgba(231,236,244,.34)", cutWeak: "rgba(231,236,244,.18)",
            speech: "rgba(163,174,192,.55)", trans: "rgba(147,179,255,.13)", warn: "#d9a862" };

function setup(canvas) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) { canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr); }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  return { ctx, w, h };
}

/** o: {t0, t1, playhead, mark, range:{in,out}, mini} */
export function drawStrip(canvas, sig, shots, o = {}) {
  const { ctx, w, h } = setup(canvas);
  if (!w || !h) return;
  if (!sig || !sig.duration) { ctx.fillStyle = "rgba(112,125,146,.35)"; ctx.fillRect(0, h / 2 - 0.5, w, 1); return; }
  const t0 = o.t0 ?? 0, t1 = o.t1 ?? sig.duration, span = Math.max(t1 - t0, 1e-6);
  const X = (t) => ((t - t0) / span) * w;
  const mini = !!o.mini;
  const L = mini
    ? { sound: null, main: [1, h - 5], speech: null, beats: [h - 4, h] }
    : { sound: [0, 15], main: [19, Math.round(h * 0.68)], speech: [Math.round(h * 0.72), Math.round(h * 0.72) + 5], beats: [Math.round(h * 0.82), h] };
  const [m0, m1] = L.main, mh = m1 - m0;

  // переходы: полупрозрачные полосы под столбиками
  for (const s of shots || []) {
    if (s.trans && s.trans[1] >= t0 && s.trans[0] <= t1) { ctx.fillStyle = C.trans; ctx.fillRect(X(s.trans[0]), 0, Math.max(2, X(s.trans[1]) - X(s.trans[0])), h); }
  }

  // громкость: столбики-индикатор уровня
  const lo = sig.loudness || [];
  if (lo.length) {
    const barPx = mini ? 2.4 : 3.2, bars = Math.max(8, Math.floor(w / barPx));
    const grad = ctx.createLinearGradient(0, m1, 0, m0);
    grad.addColorStop(0, "rgba(77,124,255,.55)"); grad.addColorStop(1, C.hi);
    ctx.fillStyle = grad;
    const n = lo.length;
    for (let k = 0; k < bars; k++) {
      const ta = t0 + (k / bars) * span, tb = t0 + ((k + 1) / bars) * span;
      if (tb < 0 || ta > sig.duration) continue;
      const i0 = Math.max(0, Math.floor((ta / sig.duration) * n)), i1 = Math.min(n - 1, Math.max(i0, Math.ceil((tb / sig.duration) * n) - 1));
      let v = 0;
      for (let i = i0; i <= i1; i++) v = Math.max(v, lo[i]);
      const bh = Math.max(1.5, v * mh);
      const x = (k / bars) * w;
      ctx.beginPath();
      ctx.roundRect(x + 0.5, m1 - bh, Math.max(1.2, w / bars - 1.2), bh, 1);
      ctx.fill();
    }
  }

  // движение: тонкая линия поверх
  const mo = sig.motion || [];
  if (!mini && mo.length) {
    ctx.beginPath();
    const n = mo.length, steps = Math.min(w, 240);
    for (let k = 0; k <= steps; k++) {
      const t = t0 + (k / steps) * span;
      const i = Math.min(n - 1, Math.max(0, Math.round((t / sig.duration) * (n - 1))));
      const y = m1 - mo[i] * mh;
      k ? ctx.lineTo((k / steps) * w, y) : ctx.moveTo(0, y);
    }
    ctx.strokeStyle = "rgba(231,236,244,.62)"; ctx.lineWidth = 1.1; ctx.stroke();
  }

  // события звука
  if (L.sound) {
    ctx.font = "600 10px Manrope, sans-serif"; ctx.textBaseline = "middle";
    for (const e of sig.events || []) {
      if (e.end < t0 || e.start > t1) continue;
      const x = X(e.start), ew = Math.max(3, X(e.end) - x);
      ctx.fillStyle = C.dim; ctx.beginPath(); ctx.roundRect(x, L.sound[0], ew, 13, 4); ctx.fill();
      if (ew > 34) { ctx.fillStyle = C.hi; ctx.save(); ctx.beginPath(); ctx.rect(x, 0, ew - 2, 15); ctx.clip(); ctx.fillText(e.ru, x + 5, 7.5); ctx.restore(); }
    }
  }

  // речь
  if (L.speech) {
    ctx.fillStyle = C.speech;
    for (const [a, b] of sig.speech || []) { if (b < t0 || a > t1) continue; ctx.beginPath(); ctx.roundRect(X(a), L.speech[0], Math.max(2, X(b) - X(a)), 5, 2.5); ctx.fill(); }
  }

  // биты и сильные доли
  const [b0, b1] = L.beats;
  for (const [t, down] of sig.beats || []) {
    if (t < t0 || t > t1) continue;
    const x = Math.round(X(t)) + 0.5;
    ctx.strokeStyle = down ? C.hi : "rgba(112,125,146,.7)"; ctx.lineWidth = down ? 2 : 1;
    ctx.beginPath(); ctx.moveTo(x, down ? b0 - (mini ? 0 : 4) : b0 + 3); ctx.lineTo(x, b1); ctx.stroke();
  }

  // склейки
  for (const s of (shots || []).slice(1)) {
    const t = s.trans ? (s.trans[0] + s.trans[1]) / 2 : s.start;
    if (t < t0 || t > t1) continue;
    const x = Math.round(X(t)) + 0.5, weak = s.agreement === "omni_only" && s.transition === "cut";
    ctx.strokeStyle = s.jump ? C.warn : weak ? C.cutWeak : C.cut; ctx.lineWidth = 1;
    ctx.setLineDash(weak ? [2, 3] : []); ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, h); ctx.stroke(); ctx.setLineDash([]);
  }

  // выбранный отрезок
  const r = o.range;
  if (r && r.in != null && r.out != null && r.out > r.in) {
    const a = X(r.in), b = X(r.out);
    ctx.fillStyle = "rgba(77,124,255,.16)"; ctx.fillRect(a, 0, b - a, h);
    ctx.fillStyle = C.blue; ctx.fillRect(Math.round(a) - 1, 0, 2, h); ctx.fillRect(Math.round(b) - 1, 0, 2, h);
  }
  // метка найденного кадра и положение плеера
  if (o.mark != null && o.mark >= t0 && o.mark <= t1) { const x = X(o.mark); ctx.fillStyle = C.hi; ctx.beginPath(); ctx.arc(x, 4, 3, 0, Math.PI * 2); ctx.fill(); }
  if (o.playhead != null && o.playhead >= t0 && o.playhead <= t1) {
    const x = Math.round(X(o.playhead)) + 0.5;
    ctx.strokeStyle = "#fff"; ctx.lineWidth = 1.5; ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, h); ctx.stroke();
    ctx.fillStyle = "#fff"; ctx.beginPath(); ctx.moveTo(x - 4, 0); ctx.lineTo(x + 4, 0); ctx.lineTo(x, 6); ctx.fill();
  }
}

/** Перерисовывает полосу при изменении размера. draw() вызывается без аргументов. */
export function watch(canvas, draw) {
  const ro = new ResizeObserver(() => draw());
  ro.observe(canvas);
  requestAnimationFrame(draw);
  return () => ro.disconnect();
}

export const timeAt = (canvas, clientX, t0, t1) => {
  const r = canvas.getBoundingClientRect();
  return t0 + Math.min(1, Math.max(0, (clientX - r.left) / r.width)) * (t1 - t0);
};
