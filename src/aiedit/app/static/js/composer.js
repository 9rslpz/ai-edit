// Строка ввода: режим поиска, фильтры, отправка. Режим решает, что именно ищем: кадр, речь, звук, объект или лучшие моменты.

import { S, on, emit, saveUi, toast } from "./state.js";
import { h, clear, icon } from "./util.js";
import { runTurn } from "./feed.js";

const MODES = [["frame", "Кадр", "frame"], ["speech", "Речь", "quote"], ["sound", "Звук", "speaker"], ["object", "Объекты", "box"], ["highlight", "Моменты", "spark"]];
const PLACEHOLDER = {
  frame: "Опишите кадр: двое идут по улице, чёрный экран, человек в пиджаке…",
  speech: "Слово или фраза из речи…",
  sound: "Какой звук: смех, аплодисменты, музыка, выстрел, сирена…",
  object: "Какой объект: человек, машина, собака, телефон, галстук…",
  highlight: "Что важно при подборе (необязательно): крупный план, смех…",
};
const WEIGHTS = [["query", "Сходство с запросом", 1], ["sound", "События звука", 1], ["loudness", "Громкость", 0.5], ["closeup", "Крупный план", 0.4], ["motion", "Движение", 0.6],
  ["dark", "Штраф: тёмный кадр", 1], ["blur", "Штраф: размытие", 0.5], ["pause", "Штраф: пауза", 0.7], ["filler", "Штраф: оговорки", 0.4]];

export function mountComposer(root) {
  const ta = h("textarea", { rows: 1, "aria-label": "Запрос", spellcheck: "false" });
  const send = h("button", { class: "send", "aria-label": "Найти", title: "Найти (Enter)" }, icon("search", 17));
  const filtersBtn = h("button", { class: "btn btn-icon btn-ghost", "aria-label": "Фильтры", title: "Фильтры", "aria-expanded": "false" }, icon("sliders", 18));
  const modes = h("div", { class: "modes", role: "radiogroup", "aria-label": "Что искать" });
  const pop = h("div", { class: "popover filters-pop", hidden: true });
  const form = h("div", { class: "composer" }, ta, h("div", { class: "composer-row" }, modes, h("div", { class: "grow" }), filtersBtn, send), pop);
  clear(root, form, h("div", { class: "hint" }, "Enter: найти. Shift+Enter: новая строка. Ctrl+K: вернуться сюда."));

  const fit = () => { ta.style.height = "auto"; ta.style.height = Math.min(160, ta.scrollHeight) + "px"; };
  const slider = (label, key, min, max, step, fmt = (v) => v) => {
    const out = h("output", {}, fmt(S.filters[key]));
    const r = h("input", { class: "range", type: "range", min, max, step, value: S.filters[key], "aria-label": label, onInput: () => { S.filters[key] = +r.value; out.textContent = fmt(+r.value); saveUi(); } });
    return h("div", { class: "field" }, h("div", { class: "row" }, h("span", { class: "lab grow" }, label), out), r);
  };

  function renderPop() {
    const items = [slider("Сколько результатов", "top_k", 3, 30, 1)];
    if (S.mode === "sound") items.push(slider("Минимальная уверенность звука", "min_prob", 0.2, 0.95, 0.05, (v) => `${Math.round(v * 100)}%`));
    if (S.mode === "highlight") {
      items.push(slider("Минимальная длина, с", "min_len", 1, 10, 0.5), slider("Максимальная длина, с", "max_len", 4, 60, 1));
      items.push(h("div", { class: "field" }, h("div", { class: "row" }, h("span", { class: "lab grow" }, "Что важнее"),
        h("button", { class: "btn btn-sm btn-ghost", onClick: () => { S.filters.weights = {}; saveUi(); renderPop(); } }, "Сбросить")),
        h("div", { class: "weights" }, WEIGHTS.map(([k, label, def]) => {
          const v = S.filters.weights[k] ?? def, out = h("output", {}, v.toFixed(1));
          const r = h("input", { class: "range", type: "range", min: 0, max: 2, step: 0.1, value: v, "aria-label": label,
            onInput: () => { const x = +r.value; out.textContent = x.toFixed(1); if (Math.abs(x - def) < 1e-6) delete S.filters.weights[k]; else S.filters.weights[k] = x; saveUi(); } });
          return h("div", { class: "weight" }, h("span", {}, label), r, out);
        })),
        h("span", { class: "sub" }, "Поощрения и штрафы складываются в счёт. Что именно дало вклад, видно в каждой карточке.")));
    }
    if (S.mode === "frame") items.push(h("span", { class: "sub" }, "Лучше описывать кадр фразой, по-английски чуть точнее. У сходства нет порога «уверенно»: смотрите на порядок результатов."));
    clear(pop, ...items);
  }
  function renderModes() {
    clear(modes, ...MODES.map(([k, label, ic]) => h("button", { class: "chip" + (S.mode === k ? " on" : ""), role: "radio", "aria-checked": String(S.mode === k),
      onClick: () => { S.mode = k; saveUi(); emit("mode"); ta.focus(); } }, icon(ic, 12), label)));
    ta.placeholder = PLACEHOLDER[S.mode];
    if (!pop.hidden) renderPop();
  }
  function submit() {
    const q = ta.value.trim();
    if (!q && S.mode !== "highlight") {
      const example = (PLACEHOLDER[S.mode].split(": ")[1] || "").split(",")[0].replace("…", "").trim();
      toast(example ? `Введите, что искать. Например: ${example}` : "Введите, что искать.", "info", 3500); ta.focus(); return;
    }
    ta.value = ""; fit(); setPop(false);
    runTurn({ kind: S.mode, query: q });
  }
  function setPop(open) {
    if (open) renderPop();
    pop.hidden = !open; filtersBtn.setAttribute("aria-expanded", String(open)); filtersBtn.classList.toggle("on", open);
  }

  send.addEventListener("click", submit);
  ta.addEventListener("input", fit);
  ta.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } });
  filtersBtn.addEventListener("click", (e) => { e.stopPropagation(); setPop(pop.hidden); });
  document.addEventListener("click", (e) => { if (!pop.hidden && !pop.contains(e.target)) setPop(false); });
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && (e.key === "k" || e.key === "K" || e.key === "л")) { e.preventDefault(); ta.focus(); ta.select(); }
    if (e.key === "Escape" && !pop.hidden) setPop(false);
  });
  on("mode", renderModes);
  on("compose", (text) => { ta.value = text; fit(); ta.focus(); ta.setSelectionRange(text.length, text.length); });
  renderModes();
}
