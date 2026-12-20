// Плеер: видео, полоса сигнала с выбором отрезка, сведения о текущем шоте, добавление в монтаж.

import { get } from "./api.js";
import { S, on, emit, select, ensure, ensureShot, fail, toast, saveUi } from "./state.js";
import { h, clear, icon, fmtT, meter, clamp } from "./util.js";
import { drawStrip, timeAt } from "./signal.js";
import { addClip } from "./plan.js";

const cur = { id: null, t: 0, ready: false, token: 0, shot: null, wordsNow: -1 };
let vid, canvas, overlay, timeRead, wordsBox, shotCard, rangeBox, ctrlPlay, root;
let raf = 0;

const curRange = () => S.range[cur.id] || { in: null, out: null };
const dur = () => S.byId[cur.id]?.duration || vid?.duration || 0;

export function setRange(id, a, b) { S.range[id] = { in: a, out: b }; if (id === cur.id) { redraw(); renderRange(); } }

/** Показывает видео id в плеере и ставит время t. Открывает вкладку «Плеер». */
export async function seekTo(id, t, { play = false } = {}) {
  S.insp = "player"; S.inspOff = false;
  if (S.sel !== id) select(id);
  emit("insp");
  await load(id);
  if (cur.id !== id || !vid) return;
  vid.currentTime = clamp(t, 0, dur() || 1e9);
  cur.t = vid.currentTime;
  if (play) vid.play().catch(() => {}); else tick(true);
}

function showOverlay(kind, msg) {
  overlay.hidden = !kind;
  if (!kind) return;
  clear(overlay, kind === "loading" || kind === "converting" ? meter() : icon("warn", 22), h("div", {}, msg));
}

async function load(id) {
  if (cur.id === id && cur.ready) return;
  const token = ++cur.token;
  cur.id = id; cur.ready = false; cur.shot = null;
  vid.removeAttribute("src"); vid.load();
  showOverlay("loading", "Открываю видео…");
  renderRange(); redraw(); renderShot();
  try {
    await Promise.all([ensure("shots", id), ensure("signals", id)]);
    if (token !== cur.token) return;
    redraw();
    for (;;) {
      const p = await get(`/api/media/${id}/playback`);
      if (token !== cur.token) return;
      if (p.status === "no_video") { showOverlay("err", "В этом файле нет видео: только звук."); return; }
      if (p.status === "ready") { vid.src = p.url; break; }
      if (p.status === "error") { showOverlay("err", `Не удалось подготовить видео для плеера. ${p.message}`); return; }
      showOverlay("converting", "Готовлю копию для плеера: исходный формат окно не показывает. Это один раз для каждого файла.");
      await new Promise((r) => setTimeout(r, 1500));
    }
    await new Promise((res, rej) => { vid.onloadedmetadata = res; vid.onerror = () => rej(new Error("Плеер не смог открыть файл. Возможно, он повреждён или в нём неподдерживаемый кодек.")); });
    if (token !== cur.token) return;
    cur.ready = true; showOverlay(null); tick(true);
  } catch (e) {
    if (token === cur.token) showOverlay("err", e.message);
  }
}

function shotAt(t) {
  const shots = S.shots[cur.id];
  if (!shots) return null;
  let lo = 0, hi = shots.length - 1;
  while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (shots[mid].start <= t + 1e-6) lo = mid; else hi = mid - 1; }
  return shots[lo];
}

function redraw() {
  if (!canvas || !cur.id) { canvas && drawStrip(canvas, null, []); return; }
  drawStrip(canvas, S.signals[cur.id], S.shots[cur.id], { playhead: cur.t, range: curRange(), t0: 0, t1: dur() });
}

function tick(force) {
  if (!vid || !cur.id) return;
  cur.t = vid.currentTime || 0;
  redraw();
  if (timeRead) clear(timeRead, h("span", { class: "tc" }, fmtT(cur.t)), h("span", { class: "of tc" }, ` / ${fmtT(dur(), 0)}`));
  const s = shotAt(cur.t);
  if (s && (force || s.idx !== cur.shot)) { cur.shot = s.idx; renderShot(); }
  markWord();
  if (!vid.paused && !vid.ended) raf = requestAnimationFrame(() => tick(false)); else raf = 0;
}

async function renderShot() {
  if (!shotCard) return;
  const id = cur.id, shots = S.shots[id];
  if (!id) { clear(shotCard, h("h3", {}, icon("film", 16), "Ничего не выбрано"), h("p", { class: "muted", style: { margin: 0 } }, "Откройте видео из библиотеки или нажмите на любой результат поиска.")); return; }
  if (!shots) { clear(shotCard, h("div", { class: "dim" }, "Загружаю разметку…")); return; }
  if (!shots.length) { clear(shotCard, h("h3", {}, icon("film", 16), "Шотов нет"), h("p", { class: "muted", style: { margin: 0 } }, "Анализ ещё не дошёл до шотов или завершился ошибкой (вкладка «О видео»).")); return; }
  const s = shotAt(cur.t) || shots[0];
  let d;
  try { d = await ensureShot(id, s.idx); } catch (e) { clear(shotCard, h("div", { class: "msg err" }, icon("err", 16), e.message)); return; }
  if (id !== cur.id || s.idx !== cur.shot && cur.shot != null) return;
  const b = d;
  const kv = [];
  const add = (k, v) => v != null && kv.push(h("dt", {}, k), h("dd", {}, v));
  add("Границы", h("span", { class: "tc" }, `${fmtT(d.start)} – ${fmtT(d.end)}`));
  add("Длина", `${(d.end - d.start).toFixed(1)} с`);
  add("Переход", d.transition_ru + (d.trans ? ` ${fmtT(d.trans[0])}–${fmtT(d.trans[1])}` : ""));
  b.motion && add("Движение", b.motion.word);
  b.loudness != null && add("Громкость", `${b.loudness.toFixed(0)} дБ`);
  b.beats && add("Биты", `${b.beats.count}${b.beats.down ? `, сильных ${b.beats.down}` : ""}`);
  wordsBox = h("div", { class: "words" }, d.words.length ? d.words.map((w, i) => h("span", { dataset: { i, a: w.start, b: w.end }, onClick: () => { vid.currentTime = w.start; tick(true); } }, w.text + " ")) : h("span", { class: "dim" }, "Речи в этом шоте нет."));
  clear(shotCard,
    h("h3", {}, icon("film", 16), `${d.id}`, h("span", { class: "dim", style: { fontWeight: 500 } }, d.transition_ru),
      d.unconfirmed && h("span", { class: "chip warn", title: "OmniShotCut видит границу, а TransNetV2 её не подтвердил: у шота с вставкой или оверлеем так бывает" }, "граница не подтверждена")),
    h("div", { class: "badges" },
      ...b.objects.map((o) => h("span", { class: "badge" }, icon("box", 12), `${o.ru}${o.count > 1 ? " ×" + o.count : ""}, ${o.size}`)),
      ...b.sound.map((e) => h("span", { class: "badge" }, icon("speaker", 12), `${e.ru} ${Math.round(e.prob * 100)}%`)),
      ...b.flags.map((f) => h("span", { class: "badge warn" }, icon("warn", 12), f))),
    wordsBox, h("dl", { class: "kv" }, kv));
  markWord();
}

function markWord() {
  if (!wordsBox) return;
  let now = -1;
  for (const el of wordsBox.children) if (el.dataset && cur.t >= +el.dataset.a && cur.t < +el.dataset.b + 0.05) { now = +el.dataset.i; break; }
  if (now === cur.wordsNow) return;
  cur.wordsNow = now;
  for (const el of wordsBox.children) el.classList?.toggle("now", el.dataset && +el.dataset.i === now);
}

function renderRange() {
  if (!rangeBox) return;
  const r = curRange(), ok = r.in != null && r.out != null && r.out > r.in && cur.id;
  const box = (label, key) => h("div", { class: "timebox" }, h("span", { class: "lab" }, label),
    h("div", { class: "row" }, h("span", { class: "v tc" }, r[key] == null ? "–" : fmtT(r[key])),
      h("button", { class: "btn btn-sm", disabled: !cur.id, onClick: () => { setRange(cur.id, key === "in" ? cur.t : r.in, key === "out" ? cur.t : r.out); }, title: key === "in" ? "Клавиша I" : "Клавиша O" }, "Здесь")));
  const shotBtn = h("button", { class: "btn", disabled: !cur.id || !S.shots[cur.id]?.length, title: "Добавить в монтаж весь текущий шот", onClick: () => {
    const s = shotAt(cur.t); if (s) addClip({ media_id: cur.id, start: s.start, end: s.end, note: s.id }).catch(fail); } }, icon("film", 15), "Шот в монтаж");
  const addBtn = h("button", { class: "btn btn-primary", disabled: !ok, onClick: () => addClip({ media_id: cur.id, start: r.in, end: r.out }).catch(fail) }, icon("plus", 15), `В монтаж${ok ? ` · ${(r.out - r.in).toFixed(1)} с` : ""}`);
  const tog = (key, label, title) => h("button", { class: "chip" + (S.snap[key] ? " on" : ""), title, "aria-pressed": String(S.snap[key]),
    onClick: () => { S.snap[key] = !S.snap[key]; saveUi(); renderRange(); } }, icon(key === "speech" ? "quote" : "wave", 12), label);
  clear(rangeBox,
    h("div", { class: "range-box" }, box("Начало", "in"), box("Конец", "out")),
    h("div", { class: "snaps" }, tog("speech", "К паузам речи", "Точки реза сдвигаются в ближайшую паузу, чтобы не рубить слова"),
      tog("beat", "К битам", "Точки реза встают на бит там, где нет речи (допуск 120 мс)"),
      r.in != null || r.out != null ? h("button", { class: "btn btn-sm btn-ghost", onClick: () => setRange(cur.id, null, null) }, "Сбросить") : null),
    h("div", { class: "row" }, addBtn, shotBtn));
}

export function mountPlayerTab(el) {
  root = el;
  vid = h("video", { playsinline: true, preload: "metadata", "aria-label": "Видео" });
  overlay = h("div", { class: "overlay", hidden: true });
  timeRead = h("div", { class: "time-read" });
  canvas = h("canvas", { "aria-label": "Полоса сигнала: громкость, движение, склейки, речь, биты. Нажмите, чтобы перейти; потяните, чтобы выбрать отрезок." });
  shotCard = h("div", { class: "card" });
  rangeBox = h("div", { class: "stack" });

  ctrlPlay = h("button", { class: "btn btn-icon", "aria-label": "Играть", onClick: toggle }, icon("play", 18));
  const jump = (dir) => () => {
    const shots = S.shots[cur.id] || []; if (!shots.length) return;
    const s = shotAt(cur.t);
    const target = dir < 0 ? (cur.t - s.start > 0.6 || s.idx === 0 ? s.start : shots[s.idx - 1].start) : (shots[s.idx + 1]?.start ?? s.start);
    vid.currentTime = target; tick(true);
  };
  const speed = h("select", { class: "select input-sm", style: { width: "74px", marginLeft: "auto" }, "aria-label": "Скорость", onChange: (e) => { vid.playbackRate = +e.target.value; } },
    [0.5, 1, 1.5, 2].map((v) => h("option", { value: v, selected: v === 1 }, `${v}×`)));
  const mute = h("button", { class: "btn btn-icon btn-ghost", "aria-label": "Звук", onClick: () => { vid.muted = !vid.muted; clear(mute, icon(vid.muted ? "mute" : "speaker", 17)); } }, icon("speaker", 17));

  clear(root,
    h("div", { class: "player" },
      h("div", { class: "screen" }, vid, overlay),
      h("div", { class: "controls" }, h("button", { class: "btn btn-icon btn-ghost", "aria-label": "Предыдущий шот", onClick: jump(-1) }, icon("prev", 17)), ctrlPlay,
        h("button", { class: "btn btn-icon btn-ghost", "aria-label": "Следующий шот", onClick: jump(1) }, icon("next", 17)), timeRead, speed, mute),
      h("div", { class: "strip-box" }, canvas,
        h("div", { class: "legend" },
          h("span", {}, h("i", { style: { background: "var(--blue-hi)" } }), "громкость"), h("span", {}, h("i", { style: { background: "var(--text-0)", height: "2px", marginTop: "3px" } }), "движение"),
          h("span", {}, h("i", { style: { background: "var(--text-1)", height: "5px" } }), "речь"), h("span", {}, h("i", { style: { background: "var(--blue-dim)", boxShadow: "inset 0 0 0 1px var(--blue-line)" } }), "звук"),
          h("span", {}, h("i", { style: { background: "var(--text-1)", width: "2px", height: "10px" } }), "склейка"))),
      rangeBox),
    shotCard);

  vid.addEventListener("play", () => { clear(ctrlPlay, icon("pause", 18)); ctrlPlay.setAttribute("aria-label", "Пауза"); if (!raf) raf = requestAnimationFrame(() => tick(false)); });
  vid.addEventListener("pause", () => { clear(ctrlPlay, icon("play", 18)); ctrlPlay.setAttribute("aria-label", "Играть"); tick(false); });
  vid.addEventListener("seeked", () => tick(true)); vid.addEventListener("timeupdate", () => { if (vid.paused) tick(false); });
  vid.addEventListener("click", toggle);

  // полоса: щелчок = перейти, перетаскивание = выбрать отрезок
  let drag = null;
  canvas.addEventListener("pointerdown", (e) => {
    if (!cur.id || !dur()) return;
    canvas.setPointerCapture(e.pointerId);
    drag = { x: e.clientX, t: timeAt(canvas, e.clientX, 0, dur()), moved: false };
  });
  canvas.addEventListener("pointermove", (e) => {
    if (!drag) return;
    if (!drag.moved && Math.abs(e.clientX - drag.x) < 5) return;
    drag.moved = true;
    const t = timeAt(canvas, e.clientX, 0, dur());
    S.range[cur.id] = { in: Math.min(drag.t, t), out: Math.max(drag.t, t) };
    redraw();
  });
  canvas.addEventListener("pointerup", (e) => {
    if (!drag) return;
    if (drag.moved) renderRange(); else { vid.currentTime = timeAt(canvas, e.clientX, 0, dur()); tick(true); }
    drag = null;
  });

  on("sel", () => { if (S.sel && S.sel !== cur.id) load(S.sel); });
  on("media", () => { if (cur.id && !S.byId[cur.id]) { cur.id = null; cur.ready = false; vid.removeAttribute("src"); vid.load(); showOverlay(null); renderRange(); redraw(); renderShot(); } });
  on("reloaded", (id) => { if (id === cur.id) { cur.ready = false; load(id); } });
  window.addEventListener("resize", redraw);
  renderRange(); renderShot(); redraw();
  if (S.sel) load(S.sel);
}

function toggle() { if (!cur.ready) return; vid.paused ? vid.play().catch(() => {}) : vid.pause(); }

// горячие клавиши плеера работают, пока фокус не в поле ввода
document.addEventListener("keydown", (e) => {
  if (!cur.id || !cur.ready || e.ctrlKey || e.metaKey || e.altKey) return;
  const t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return;
  if (S.insp !== "player" || S.inspOff) return;
  if (e.code === "Space") { e.preventDefault(); toggle(); }
  else if (e.key === "i" || e.key === "I" || e.key === "ш" || e.key === "Ш") setRange(cur.id, cur.t, curRange().out);
  else if (e.key === "o" || e.key === "O" || e.key === "щ" || e.key === "Щ") setRange(cur.id, curRange().in, cur.t);
  else if (e.key === "ArrowLeft" || e.key === "ArrowRight") { e.preventDefault(); vid.currentTime = clamp(vid.currentTime + (e.key === "ArrowLeft" ? -1 : 1) * (e.shiftKey ? 0.1 : 1), 0, dur()); tick(true); }
});
