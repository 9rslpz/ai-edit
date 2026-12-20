// Лента: запросы пользователя и ответы-карточки. Каждая карточка показывает кадр, время, форму звука и действия.

import { post } from "./api.js";
import { S, on, emit, ensure, saveUi, toast, fail } from "./state.js";
import { h, clear, icon, fmtT, fmtDur, highlight, plural, meter } from "./util.js";
import { drawStrip, watch } from "./signal.js";
import { seekTo, setRange } from "./player.js";
import { addClip } from "./plan.js";
import { openAddModal } from "./modals.js";

const KIND = { frame: ["Кадр", "frame"], speech: ["Речь", "quote"], sound: ["Звук", "speaker"], object: ["Объекты", "box"], highlight: ["Моменты", "spark"] };
let uid = 0;

function miniStrip(hit) {
  const canvas = h("canvas", { class: "strip", "aria-hidden": "true" });
  const pad = Math.max(1.5, (hit.end - hit.start) * 0.9);
  const draw = () => drawStrip(canvas, S.signals[hit.media_id], S.shots[hit.media_id] || [], { t0: Math.max(0, hit.start - pad), t1: hit.end + pad, range: { in: hit.start, out: hit.end }, mark: hit.kind === "frame" ? hit.frame_time : null, mini: true });
  Promise.all([ensure("signals", hit.media_id), ensure("shots", hit.media_id)]).then(() => watch(canvas, draw)).catch(() => {});
  return canvas;
}

function noteFor(hit, turn) {
  if (hit.kind === "speech") return `«${hit.text.slice(0, 60)}»`;
  if (hit.kind === "highlight") return hit.parts.filter((p) => p.value > 0).slice(0, 2).map((p) => p.title).join(", ");
  return [hit.title, turn.query].filter(Boolean).join(": ").slice(0, 70);
}

function hitView(hit, turn) {
  const badges = [];
  const b = hit.brief;
  if (b) {
    if (hit.transition_ru && hit.transition_ru !== "начало") badges.push(h("span", { class: "badge" }, icon("scissors", 12), hit.transition_ru));
    for (const o of b.objects.slice(0, 3)) badges.push(h("span", { class: "badge" }, icon("box", 12), `${o.ru}${o.count > 1 ? " ×" + o.count : ""}, ${o.size}`));
    for (const e of b.sound.slice(0, 2)) badges.push(h("span", { class: "badge" }, icon("speaker", 12), `${e.ru} ${Math.round(e.prob * 100)}%`));
    if (b.motion) badges.push(h("span", { class: "badge" }, icon("wave", 12), `движение: ${b.motion.word}`));
    if (b.unconfirmed) badges.push(h("span", { class: "badge warn", title: "OmniShotCut видит эту границу, а TransNetV2 не подтвердил" }, icon("warn", 12), "граница не подтверждена"));
  }
  const body = [
    h("div", { class: "top" },
      h("span", { class: "title" }, hit.title || hit.shot_id || ""),
      h("span", { class: "range-t tc" }, `${fmtT(hit.start)} – ${fmtT(hit.end)}`),
      hit.weak && h("span", { class: "chip warn", title: "Сходство ниже порога: возможно, такого в кадрах нет" }, "слабое совпадение"),
      h("span", { class: "score" }, hit.score_text)),
    h("div", { class: "vname trunc" }, hit.media_name),
  ];
  if (hit.kind === "speech") body.push(h("div", { class: "quote" }, highlight(hit.text, turn.query)));
  else if (hit.kind === "frame" && b?.speech?.text) body.push(h("div", { class: "quote" }, b.speech.text));
  if (hit.kind === "highlight") {
    if (hit.text) body.push(h("div", { class: "quote" }, hit.text));
    const max = Math.max(0.5, ...hit.parts.map((p) => Math.abs(p.value)));
    body.push(h("div", { class: "parts" }, hit.parts.map((p) => h("div", { class: "part" + (p.value < 0 ? " neg" : "") },
      h("span", {}, p.title, p.detail && h("span", { class: "dim" }, " " + p.detail)),
      h("div", { class: "bar" }, h("i", { style: { left: "0", width: `${Math.min(100, (Math.abs(p.value) / max) * 100)}%` } })),
      h("span", { class: "v" }, (p.value > 0 ? "+" : "−") + Math.abs(p.value).toFixed(2))))));
  }
  if (badges.length) body.push(h("div", { class: "badges" }, badges));
  body.push(miniStrip(hit));
  body.push(h("div", { class: "acts" },
    h("button", { class: "btn btn-sm btn-primary", onClick: (e) => { e.stopPropagation(); addClip({ media_id: hit.media_id, start: hit.start, end: hit.end, note: noteFor(hit, turn) }).catch(fail); } }, icon("plus", 13), "В монтаж"),
    h("button", { class: "btn btn-sm", onClick: (e) => { e.stopPropagation(); open(hit, true); } }, icon("play", 12), "Смотреть")));

  const el = h("div", { class: "hit", role: "button", tabindex: 0, onClick: () => open(hit, false), onKeydown: (e) => { if (e.key === "Enter") open(hit, false); } },
    h("div", { class: "pic", style: hit.thumb ? { backgroundImage: `url(${hit.thumb})` } : {} }, h("span", { class: "t tc" }, fmtT(hit.frame_time ?? hit.start))),
    h("div", { class: "body" }, body));
  return el;
}

function open(hit, play) {
  setRange(hit.media_id, hit.start, hit.end);
  seekTo(hit.media_id, hit.kind === "highlight" ? hit.start : hit.frame_time ?? hit.start, { play }).catch(fail);
}

function turnView(t) {
  const [label, ic] = KIND[t.kind];
  const q = h("div", { class: "turn-q" }, h("span", { class: "chip on" }, icon(ic, 12), label), t.query && h("span", { class: "q" }, t.query),
    h("span", { class: "chip plain", title: "Где искали" }, t.scopeName));
  let a;
  if (t.status === "loading") {
    a = h("div", { class: "hits" }, t.note && h("div", { class: "msg" }, meter(), h("span", {}, t.note)), h("div", { class: "skeleton" }), h("div", { class: "skeleton", style: { opacity: ".6" } }));
  } else if (t.status === "error") {
    a = h("div", { class: "msg err" }, icon("err", 18), h("div", {}, h("div", {}, t.error), h("div", { class: "row", style: { marginTop: "8px" } }, h("button", { class: "btn btn-sm", onClick: () => runTurn({ ...t, retry: t.id }) }, icon("refresh", 13), "Повторить"))));
  } else {
    const n = t.items.length;
    a = h("div", { style: { display: "grid", gap: "10px" } },
      h("div", { class: "turn-head" }, h("span", {}, n ? `Найдено: ${n}` : "Ничего не найдено"), h("span", { class: "dim" }, `${(t.ms / 1000).toFixed(1)} с`),
        h("span", { class: "spacer" }), h("button", { class: "btn btn-icon btn-sm btn-ghost", title: "Убрать из ленты", "aria-label": "Убрать из ленты", onClick: () => { S.turns = S.turns.filter((x) => x.id !== t.id); saveUi(); emit("turns"); } }, icon("close", 13))),
      t.missing?.length ? h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, "Нет сигналов: ", h("b", {}, t.missing.join(", ")), ". Их слагаемые считаются нулевыми.")) : null,
      n ? h("div", { class: "hits" }, t.items.map((it) => hitView(it, t))) : h("div", { class: "msg" }, icon("info", 18), h("span", {}, emptyHint(t))));
  }
  return h("article", { class: "turn", dataset: { id: t.id } }, q, a);
}

function emptyHint(t) {
  return ({ speech: "В речи такой фразы нет. Попробуйте одно слово или другую форму слова.", sound: "Такого звука с этой уверенностью нет. Снизьте порог в фильтрах.",
    object: "Такого объекта в кадрах не нашлось.", frame: "Совпадений нет. Опишите кадр иначе.", highlight: "Подходящих отрезков нет: файл короче минимальной длины." })[t.kind];
}

export async function runTurn(spec) {
  const kind = spec.kind, query = (spec.query || "").trim();
  const scope = spec.scope !== undefined ? spec.scope : S.scope;
  const scopeName = scope ? (S.byId[scope]?.name || scope) : "по всем видео";
  const turn = spec.retry ? S.turns.find((x) => x.id === spec.retry) : null;
  const t = turn || { id: ++uid + Date.now(), kind, query, scope, scopeName };
  Object.assign(t, { status: "loading", error: null, items: [], note: null });
  if (!turn) S.turns.push(t);
  emit("turns", { scrollEnd: true });
  const t0 = performance.now();
  const slow = setTimeout(() => { if (t.status === "loading") { t.note = kind === "frame" || (kind === "highlight" && query) ? "Загружаю модель смысла кадров: первый запрос занимает несколько секунд." : "Считаю…"; emit("turns"); } }, 1800);
  const f = spec.filters || S.filters;
  try {
    let r;
    if (kind === "highlight") {
      const target = scope || S.sel;
      if (!target) throw new Error("Для подбора моментов выберите одно видео: откройте его в библиотеке или нажмите на лупу рядом с ним.");
      t.scopeName = S.byId[target]?.name || target;
      r = await post("/api/highlights", { media_id: target, query: query || null, weights: Object.keys(f.weights).length ? f.weights : null, top_k: f.top_k, min_len: f.min_len, max_len: f.max_len });
      t.missing = r.missing;
    } else {
      r = await post("/api/search", { kind, query, media_id: scope, top_k: f.top_k, min_prob: f.min_prob });
    }
    t.items = r.items; t.status = "done"; t.ms = performance.now() - t0;
  } catch (e) {
    t.status = "error"; t.error = e.message;
  } finally { clearTimeout(slow); }
  saveUi(); emit("turns", { scrollEnd: true });
}

export function mountFeed(root, wrap) {
  function hero() {
    if (!S.media.length) {
      return h("section", { class: "hero" },
        h("h1", {}, "Добавьте первое видео"),
        h("p", {}, "VOLUMED разберёт его на шоты, речь, звук, ритм и объекты, а потом позволит искать моменты и собирать из них монтаж для Premiere. Всё считается на этом компьютере."),
        h("div", { class: "dropzone", id: "dz" }, h("div", { class: "muted" }, "Перетащите файл в окно или выберите его."),
          h("button", { class: "btn btn-primary", onClick: () => openAddModal() }, icon("plus", 16), "Добавить видео")));
    }
    const fill = (mode, text) => () => { S.mode = mode; saveUi(); emit("mode"); emit("compose", text); };
    return h("section", { class: "hero" },
      h("h1", {}, "Что найти в видео?"),
      h("p", {}, "Опишите кадр, фразу или звук. Каждый результат показывает лучший кадр и форму звука этого момента, а нужное уходит в монтаж одной кнопкой."),
      h("div", { class: "starters" },
        h("button", { class: "starter", onClick: fill("frame", "двое идут по улице") }, h("b", {}, "Найти кадр"), h("span", {}, "двое идут по улице, чёрный экран, крупный план лица")),
        h("button", { class: "starter", onClick: fill("sound", "смех") }, h("b", {}, "Найти звук"), h("span", {}, "смех, аплодисменты, музыка, выстрел")),
        h("button", { class: "starter", onClick: fill("speech", "") }, h("b", {}, "Найти фразу"), h("span", {}, "слово или выражение из речи, с таймкодом")),
        h("button", { class: "starter", onClick: () => runTurn({ kind: "highlight", query: "" }) }, h("b", {}, "Подобрать лучшие моменты"), h("span", {}, "по громкости, движению, звуку и крупности кадра"))));
  }

  function render(info) {
    clear(root, S.turns.length ? S.turns.map(turnView) : hero());
    if (info?.scrollEnd && wrap) requestAnimationFrame(() => wrap.scrollTo({ top: wrap.scrollHeight, behavior: "smooth" }));
  }
  // стартовый экран зависит только от того, есть ли видео: опрос библиотеки не должен его пересоздавать под курсором
  let heroHasMedia = !!S.media.length;
  on("turns", render);
  on("media", () => { if (!S.turns.length && heroHasMedia !== !!S.media.length) { heroHasMedia = !!S.media.length; render(); } });
  render();
}
