// Плеер: видео, полоса сигнала с выбором отрезка, сведения о текущем шоте, добавление в монтаж.

import { get, post } from "./api.js";
import { S, on, emit, select, ensure, ensureShot, invalidateMedia, fail, toast, saveUi } from "./state.js";
import { h, clear, icon, fmtT, meter, clamp } from "./util.js";
import { drawStrip, timeAt } from "./signal.js";
import { addClip } from "./plan.js";
import { t, fmtTransition, fmtObj, fmtSound, fmtMotion } from "./i18n.js";

const cur = { id: null, t: 0, ready: false, token: 0, shot: null, wordsNow: -1, wordsList: [], wordsWin: [-1, -1] };
let vid, canvas, overlay, timeRead, timeCurEl, timeDurEl, lastTimeStr = "", lastDurStr = "", wordsBox, shotCard, rangeBox, ctrlPlay, root;
let _loopHandle = 0;
let _loopMode = null;
let lastMetaTick = 0;
let _pendingSeek = null;
let _lastSeekAt = 0;
let _seekTimer = 0;
const SEEK_MIN_INTERVAL_MS = 90;

const curRange = () => S.range[cur.id] || { in: null, out: null };
const dur = () => S.byId[cur.id]?.duration || vid?.duration || 0;

function shouldRunLoop() {
  return !document.hidden && S.insp === "player" && !S.inspOff && vid && vid.isConnected && !vid.paused && !vid.ended;
}

function stopLoop() {
  if (!_loopHandle) return;
  if (_loopMode === "rvfc" && typeof vid?.cancelVideoFrameCallback === "function") vid.cancelVideoFrameCallback(_loopHandle);
  else cancelAnimationFrame(_loopHandle);
  _loopHandle = 0;
  _loopMode = null;
}

function scheduleNextLoop() {
  if (_loopHandle) return;
  const run = () => {
    _loopHandle = 0;
    if (!shouldRunLoop()) return;
    tick(false);
    scheduleNextLoop();
  };
  if (typeof vid?.requestVideoFrameCallback === "function") {
    _loopMode = "rvfc";
    _loopHandle = vid.requestVideoFrameCallback(run);
  } else {
    _loopMode = "raf";
    _loopHandle = requestAnimationFrame(run);
  }
}

function syncLoop() {
  if (shouldRunLoop()) scheduleNextLoop();
  else stopLoop();
}

function flushSeek() {
  if (_pendingSeek === null || !vid || vid.seeking) return;
  const now = performance.now();
  const wait = SEEK_MIN_INTERVAL_MS - (now - _lastSeekAt);
  if (!_pendingSeek.exact && wait > 0) {
    if (!_seekTimer) _seekTimer = setTimeout(() => { _seekTimer = 0; flushSeek(); }, wait);
    return;
  }
  const { t, exact } = _pendingSeek;
  _pendingSeek = null;
  _lastSeekAt = now;
  const clamped = clamp(t, 0, dur() || 1e9);
  if (!exact && typeof vid.fastSeek === "function") vid.fastSeek(clamped);
  else vid.currentTime = clamped;
}

function requestSeek(t, { exact = false } = {}) {
  cur.t = clamp(t, 0, dur() || 1e9);
  redraw();
  updateTimeRead();
  _pendingSeek = { t: cur.t, exact };
  flushSeek();
}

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
  showOverlay("loading", t("pl_opening"));
  renderRange(); redraw(); renderShot();
  try {
    await Promise.all([ensure("shots", id), ensure("signals", id)]);
    if (token !== cur.token) return;
    redraw();
    for (;;) {
      const p = await get(`/api/media/${id}/playback`);
      if (token !== cur.token) return;
      if (p.status === "no_video") { showOverlay("err", t("pl_no_video")); return; }
      if (p.status === "ready") { vid.src = p.url; break; }
      if (p.status === "error") { showOverlay("err", `${t("pl_err_open")} ${p.message}`); return; }
      showOverlay("converting", t("pl_converting"));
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

function updateTimeRead() {
  if (!timeCurEl) return;
  const sCur = fmtT(cur.t), sDur = ` / ${fmtT(dur(), 0)}`;
  if (sCur !== lastTimeStr) { lastTimeStr = sCur; timeCurEl.textContent = sCur; }
  if (sDur !== lastDurStr) { lastDurStr = sDur; timeDurEl.textContent = sDur; }
}

function tick(force) {
  if (!vid || !cur.id) return;
  cur.t = vid.currentTime || 0;
  redraw();
  updateTimeRead();
  const nowMs = performance.now();
  if (force || nowMs - lastMetaTick >= 80) {
    lastMetaTick = nowMs;
    const s = shotAt(cur.t);
    if (s && (force || s.idx !== cur.shot)) { cur.shot = s.idx; renderShot(); }
    markWord();
  }
}

function renderWordsWindow() {
  if (!wordsBox) return;
  const ws = cur.wordsList;
  if (!ws.length) {
    cur.wordsWin = [0, 0];
    clear(wordsBox, h("span", { class: "dim" }, t("pl_no_speech_shot")));
    return;
  }
  // Для коротких шотов (<= 350 слов) рендерим целиком; для длинных планов — окно +-140 слов вокруг cur.t (чтобы не вставлять 9000 span в DOM)
  let lo = 0, hi = ws.length;
  if (ws.length > 350) {
    let l = 0, r = ws.length - 1, midIdx = 0;
    while (l <= r) {
      const m = (l + r) >> 1;
      if (ws[m].start <= cur.t) { midIdx = m; l = m + 1; } else r = m - 1;
    }
    lo = Math.max(0, midIdx - 120);
    hi = Math.min(ws.length, midIdx + 160);
  }
  if (cur.wordsWin[0] === lo && cur.wordsWin[1] === hi) return;
  cur.wordsWin = [lo, hi];
  cur.wordsNow = -1;
  cur._wordEls = [];
  const frag = document.createDocumentFragment();
  if (lo > 0) frag.append(h("span", { class: "dim" }, "… "));
  for (let i = lo; i < hi; i++) {
    const w = ws[i];
    const sp = document.createElement("span");
    sp.textContent = w.text + " ";
    sp.onclick = () => { vid.currentTime = w.start; tick(true); };
    cur._wordEls.push({ el: sp, a: w.start, b: w.end });
    frag.append(sp);
  }
  if (hi < ws.length) frag.append(h("span", { class: "dim" }, " …"));
  wordsBox.replaceChildren(frag);
}

async function renderShot() {
  if (!shotCard) return;
  const id = cur.id, shots = S.shots[id];
  if (!id) { clear(shotCard, h("h3", {}, icon("film", 16), t("pl_none_sel")), h("p", { class: "muted", style: { margin: 0 } }, t("pl_none_hint"))); return; }
  if (!shots) { clear(shotCard, h("div", { class: "dim" }, t("pl_loading_meta"))); return; }
  if (!shots.length) { clear(shotCard, h("h3", {}, icon("film", 16), t("pl_no_shots")), h("p", { class: "muted", style: { margin: 0 } }, t("pl_no_shots_hint"))); return; }
  const s = shotAt(cur.t) || shots[0];
  let d;
  try { d = await ensureShot(id, s.idx); } catch (e) { clear(shotCard, h("div", { class: "msg err" }, icon("err", 16), e.message)); return; }
  if (id !== cur.id || s.idx !== cur.shot && cur.shot != null) return;
  const b = d;
  const kv = [];
  const add = (k, v) => v != null && kv.push(h("dt", {}, k), h("dd", {}, v));
  add(t("pl_bounds"), h("span", { class: "tc" }, `${fmtT(d.start)} – ${fmtT(d.end)}`));
  add(t("pl_length"), `${(d.end - d.start).toFixed(1)} s`);
  add(t("pl_transition"), fmtTransition(d.transition, d.transition_ru) + (d.trans ? ` ${fmtT(d.trans[0])}–${fmtT(d.trans[1])}` : ""));
  b.motion && add(t("motion"), fmtMotion(b.motion));
  b.loudness != null && add(t("loudness"), `${b.loudness.toFixed(0)} dB`);
  b.beats && add(t("pl_beats"), `${b.beats.count}${b.beats.down ? ` (${b.beats.down})` : ""}`);
  cur.wordsList = d.words || [];
  cur.wordsWin = [-1, -1];
  wordsBox = h("div", { class: "words" });
  renderWordsWindow();
  clear(shotCard,
    h("h3", {}, icon("film", 16), `${d.id}`, h("span", { class: "dim", style: { fontWeight: 500 } }, fmtTransition(d.transition, d.transition_ru)),
      d.unconfirmed && h("span", { class: "chip warn" }, t("unconfirmed_cut")),
      d.idx > 0 && h("button", { class: "btn btn-sm btn-ghost", style: { marginLeft: "auto" }, title: t("merge_cut_tip"), onClick: async () => {
        try {
          const res = await post(`/api/media/${id}/shots/${d.idx}/merge`, {});
          invalidateMedia(id, ["shots", "shotInfo"]);
          S.shots[id] = res.items;
          cur.shot = Math.max(0, d.idx - 1);
          redraw();
          renderShot();
          toast(t("merge_cut") + " ✓");
        } catch (err) { fail(err); }
      } }, icon("scissors", 13), t("merge_cut"))),
    h("div", { class: "badges" },
      ...b.objects.map((o) => h("span", { class: "badge" }, icon("box", 12), fmtObj(o))),
      ...b.sound.map((e) => h("span", { class: "badge" }, icon("speaker", 12), `${fmtSound(e)} ${Math.round(e.prob * 100)}%`)),
      ...b.flags.map((f) => h("span", { class: "badge warn" }, icon("warn", 12), f))),
    wordsBox, h("dl", { class: "kv" }, kv));
  markWord();
}

function markWord() {
  if (!wordsBox || !cur.wordsList.length) return;
  // Если ушли за пределы текущего окна в длинном шоте -> сдвигаем окно
  if (cur.wordsList.length > 350) {
    const [lo, hi] = cur.wordsWin;
    if (lo < 0 || cur.t < cur.wordsList[lo].start || (hi < cur.wordsList.length && cur.t > cur.wordsList[hi - 1].end)) {
      renderWordsWindow();
    }
  }
  const els = cur._wordEls || [];
  if (!els.length) return;
  // Бинарный поиск по отсортированному массиву
  let l = 0, r = els.length - 1, now = -1;
  while (l <= r) {
    const m = (l + r) >> 1;
    if (cur.t >= els[m].a) {
      if (cur.t < els[m].b + 0.05) { now = m; break; }
      l = m + 1;
    } else {
      r = m - 1;
    }
  }
  if (now === cur.wordsNow) return;
  if (cur.wordsNow >= 0 && els[cur.wordsNow]) els[cur.wordsNow].el.classList.remove("now");
  cur.wordsNow = now;
  if (now >= 0 && els[now]) els[now].el.classList.add("now");
}

function renderRange() {
  if (!rangeBox) return;
  const r = curRange(), ok = r.in != null && r.out != null && r.out > r.in && cur.id;
  const box = (label, key) => h("div", { class: "timebox" }, h("span", { class: "lab" }, label),
    h("div", { class: "row" }, h("span", { class: "v tc" }, r[key] == null ? "–" : fmtT(r[key])),
      h("button", { class: "btn btn-sm", disabled: !cur.id, onClick: () => { setRange(cur.id, key === "in" ? cur.t : r.in, key === "out" ? cur.t : r.out); }, title: key === "in" ? "I" : "O" }, t("pl_here"))));
  const shotBtn = h("button", { class: "btn", disabled: !cur.id || !S.shots[cur.id]?.length, onClick: () => {
    const s = shotAt(cur.t); if (s) addClip({ media_id: cur.id, start: s.start, end: s.end, note: s.id }).catch(fail); } }, icon("film", 15), t("pl_shot_to_plan"));
  const addBtn = h("button", { class: "btn btn-primary", disabled: !ok, onClick: () => addClip({ media_id: cur.id, start: r.in, end: r.out }).catch(fail) }, icon("plus", 15), `${t("to_plan")}${ok ? ` · ${(r.out - r.in).toFixed(1)} s` : ""}`);
  const tog = (key, label) => h("button", { class: "chip" + (S.snap[key] ? " on" : ""), "aria-pressed": String(S.snap[key]),
    onClick: () => { S.snap[key] = !S.snap[key]; saveUi(); renderRange(); } }, icon(key === "speech" ? "quote" : "wave", 12), label);
  clear(rangeBox,
    h("div", { class: "range-box" }, box(t("pl_in"), "in"), box(t("pl_out"), "out")),
    h("div", { class: "snaps" }, tog("speech", t("pl_snap_speech")),
      tog("beat", t("pl_snap_beat")),
      r.in != null || r.out != null ? h("button", { class: "btn btn-sm btn-ghost", onClick: () => setRange(cur.id, null, null) }, t("reset")) : null),
    h("div", { class: "row" }, addBtn, shotBtn));
}

export function mountPlayerTab(el) {
  root = el;
  vid = h("video", { playsinline: true, preload: "metadata", "aria-label": "Video" });
  overlay = h("div", { class: "overlay", hidden: true });
  timeCurEl = h("span", { class: "tc" }, "0:00");
  timeDurEl = h("span", { class: "of tc" }, "");
  timeRead = h("div", { class: "time-read" }, timeCurEl, timeDurEl);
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
          h("span", {}, h("i", { style: { background: "var(--blue-hi)" } }), t("pl_leg_loud")), h("span", {}, h("i", { style: { background: "var(--text-0)", height: "2px", marginTop: "3px" } }), t("pl_leg_motion")),
          h("span", {}, h("i", { style: { background: "var(--text-1)", height: "5px" } }), t("pl_leg_speech")), h("span", {}, h("i", { style: { background: "var(--blue-dim)", boxShadow: "inset 0 0 0 1px var(--blue-line)" } }), t("pl_leg_sound")),
          h("span", {}, h("i", { style: { background: "var(--text-1)", width: "2px", height: "10px" } }), t("pl_leg_cut")))),
      rangeBox),
    shotCard);

  vid.addEventListener("play", () => { clear(ctrlPlay, icon("pause", 18)); ctrlPlay.setAttribute("aria-label", "Pause"); syncLoop(); });
  vid.addEventListener("pause", () => { clear(ctrlPlay, icon("play", 18)); ctrlPlay.setAttribute("aria-label", "Play"); stopLoop(); tick(false); });
  vid.addEventListener("ended", () => { stopLoop(); tick(true); });
  vid.addEventListener("seeked", () => { tick(true); flushSeek(); });
  vid.addEventListener("timeupdate", () => { if (vid.paused) tick(false); });
  vid.addEventListener("click", toggle);

  // полоса: щелчок = перейти, перетаскивание = выбрать отрезок (throttled seek)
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
    requestSeek(t, { exact: false });
  });
  canvas.addEventListener("pointerup", (e) => {
    if (!drag) return;
    if (drag.moved) renderRange();
    else requestSeek(timeAt(canvas, e.clientX, 0, dur()), { exact: true });
    drag = null;
  });

  document.addEventListener("visibilitychange", syncLoop);
  on("insp", syncLoop);
  on("layout", syncLoop);
  on("sel", () => { if (S.sel && S.sel !== cur.id) load(S.sel); });
  on("media", () => { if (cur.id && !S.byId[cur.id]) { stopLoop(); cur.id = null; cur.ready = false; vid.removeAttribute("src"); vid.load(); showOverlay(null); renderRange(); redraw(); renderShot(); } });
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
